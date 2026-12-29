"""FHIR integration service, batch fetcher, and Neo4j graph upsert for DICOM-FHIR graph server."""

from __future__ import annotations

import asyncio
import base64
import html
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from typing import Any, LiteralString, Mapping, Optional, Sequence, Union
from urllib.parse import urlsplit

import httpx
from fhir.resources.R4B.condition import Condition
from fhir.resources.R4B.diagnosticreport import DiagnosticReport
from fhir.resources.R4B.encounter import Encounter
from fhir.resources.R4B.imagingstudy import ImagingStudy
from fhir.resources.R4B.location import Location
from fhir.resources.R4B.observation import Observation
from fhir.resources.R4B.organization import Organization
from fhir.resources.R4B.patient import Patient
from fhir.resources.R4B.practitioner import Practitioner
from fhir.resources.R4B.procedure import Procedure
from fhir.resources.R4B.servicerequest import ServiceRequest
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from gosmart_graphite.actor.audit_actor import record_audit
from gosmart_graphite.core.config import get_settings
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.db.neo4j import Neo4jClient, neo4j_client
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.model.auditable import AuditableRelation, generate_deterministic_id
from gosmart_graphite.model.auth import BelongsToRelation
from gosmart_graphite.model.fhir import (
    BasedOnRelation,
    BasedOnStudyRelation,
    CodedQuantitySummary,
    ConditionNode,
    ConditionSummary,
    ContainsRelation,
    CreatesRelation,
    DiagnosticReportAttachment,
    DiagnosticReportNode,
    DiagnosticReportSummary,
    EncounterClinicalContext,
    EncounterNode,
    EncounterOrderGroup,
    EncounterParticipantSummary,
    EncounterSummary,
    FhirBelongsToRelation,
    FHIRDomainResourceNode,
    FHIRPatientNode,
    FhirPerformedAtRelation,
    FHIRResourceContextType,
    FulfilledByRelation,
    HasEncounterRelation,
    ImagingStudyNode,
    ImagingStudySummary,
    LocationNode,
    LocationSummary,
    MatchedStudyRef,
    ObservationComponentSummary,
    ObservationNode,
    ObservationSummary,
    OrganizationNode,
    OrganizationSummary,
    PartOfRelation,
    PatientSummary,
    PerformedInRelation,
    PerformsRelation,
    PractitionerNode,
    PractitionerSummary,
    ProcedureNode,
    ProcedureSummary,
    ReferencesInstanceRelation,
    ReferencesSeriesRelation,
    ReferencesStudyRelation,
    RequestsRelation,
    SameAsRelation,
    ServiceProviderRelation,
    ServiceRequestLocatorResult,
    ServiceRequestNode,
    ServiceRequestSummary,
    SubjectRelation,
    SupportsReportRelation,
    flatten_codings,
    flatten_identifiers,
    format_codeable_concept_short,
    format_coding_macro,
    format_coding_macro_short,
    format_reference_macro,
)
from gosmart_graphite.service.graph_service import GraphService, graph_service

logger = get_logger("gosmart_gs.fhir_service")

_AUDIT_INTERNAL_FIELDS = frozenset({"id", "Action", "ActedAt", "ActedBy", "CreatedAt", "UpdatedAt", "ExpiresAt"})
_DATETIME_ADAPTER: TypeAdapter[datetime] = TypeAdapter(datetime)


class EncounterContext(BaseModel):
    """Raw JSON-compatible dictionary context of an encounter and all related FHIR resources."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    encounter: Union[dict[str, Any], Encounter]
    patient: Optional[dict[str, Any]] = None
    conditions: list[dict[str, Any]] = Field(default_factory=list)
    diagnostic_reports: list[dict[str, Any]] = Field(default_factory=list)
    imaging_studies: list[dict[str, Any]] = Field(default_factory=list)
    observations: list[dict[str, Any]] = Field(default_factory=list)
    procedures: list[dict[str, Any]] = Field(default_factory=list)
    serviceRequests: list[dict[str, Any]] = Field(default_factory=list)
    locations: list[dict[str, Any]] = Field(default_factory=list)
    organizations: list[dict[str, Any]] = Field(default_factory=list)
    practitioners: list[dict[str, Any]] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class EncRelevantResources(BaseModel):
    """Validated strongly-typed FHIR domain resources related to an Encounter."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    encounter: Optional[Encounter] = None
    patient: Optional[Patient] = None
    conditions: list[Condition] = Field(default_factory=list)
    diagnostic_reports: list[DiagnosticReport] = Field(default_factory=list)
    imaging_studies: list[ImagingStudy] = Field(default_factory=list)
    observations: list[Observation] = Field(default_factory=list)
    procedures: list[Procedure] = Field(default_factory=list)
    serviceRequests: list[ServiceRequest] = Field(default_factory=list)
    locations: list[Location] = Field(default_factory=list)
    organizations: list[Organization] = Field(default_factory=list)
    practitioners: list[Practitioner] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


# =============================================================================
# FHIR R4B Resource -> FHIRDomainResourceNode Conversion Helpers
# =============================================================================


def _extract_fhir_meta(resource_json: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Extract FHIR Resource.meta.versionId and meta.lastUpdated strings from serialized JSON."""
    if not resource_json:
        return None, None
    try:
        parsed = json.loads(resource_json)
    except Exception:
        return None, None
    if not isinstance(parsed, Mapping):
        return None, None
    meta = parsed.get("meta")
    if not isinstance(meta, Mapping):
        return None, None
    version_id = meta.get("versionId")
    last_updated = meta.get("lastUpdated")
    norm_version = str(version_id).strip() if version_id is not None and str(version_id).strip() else None
    norm_updated = str(last_updated).strip() if last_updated is not None and str(last_updated).strip() else None
    return norm_version, norm_updated


def _extract_reference(ref_obj: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Convert a raw FHIR Reference dict into a Reference Macro ('reference|display' or 'reference')."""
    if not isinstance(ref_obj, Mapping):
        return None
    macro = format_reference_macro(ref_obj.get("reference"), ref_obj.get("display"))
    return macro if macro else None


def _extract_references(ref_list: Optional[Sequence[Mapping[str, Any]]]) -> Optional[list[str]]:
    """Convert a sequence of raw FHIR Reference dicts into a list of Reference Macros."""
    if not ref_list:
        return None
    macros: list[str] = []
    for item in ref_list:
        macro = _extract_reference(item)
        if macro:
            macros.append(macro)
    return macros if macros else None


def _parse_fhir_datetime(value: Any) -> Optional[datetime]:
    """Parse a FHIR date/dateTime value into a Python datetime, or None if absent."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return _DATETIME_ADAPTER.validate_python(value)


def _extract_identifier_types(identifiers: Optional[Sequence[Mapping[str, Any]]]) -> Optional[list[str]]:
    """Extract and flatten Identifier.type CodableConcepts from a list of FHIR Identifiers."""
    if not identifiers:
        return None
    types = [
        ident["type"] for ident in identifiers if isinstance(ident, Mapping) and isinstance(ident.get("type"), Mapping)
    ]
    codings = flatten_codings(types)
    return codings if codings else None


def _parse_reference_macro(
    ref_macro: Optional[str],
    default_type: Optional[str] = None,
) -> Optional[tuple[str, str, Optional[str]]]:
    """Parse a Reference Macro ('Type/id|display' or 'id|display') into (resource_type, resource_id, display)."""
    if not ref_macro:
        return None
    parts = ref_macro.split("|", 1)
    ref_part = parts[0].strip().rstrip("/")
    display = parts[1].strip() or None if len(parts) > 1 else None
    if not ref_part or ref_part.startswith("#"):
        return None
    if "/" in ref_part:
        segments = [p for p in ref_part.split("/") if p]
        if len(segments) >= 4 and segments[-2] == "_history":
            return segments[-4], segments[-3], display
        if len(segments) >= 2:
            return segments[-2], segments[-1], display
    if default_type:
        return default_type, ref_part, display
    return None


def _normalize_reference_target(ref_macro: Optional[str], default_type: Optional[str] = None) -> Optional[str]:
    """Normalize a Reference Macro (e.g. 'Patient/3426|Jane Doe') into 'ResourceType/id'."""
    parsed = _parse_reference_macro(ref_macro, default_type=default_type)
    if parsed:
        return f"{parsed[0]}/{parsed[1]}"
    if not ref_macro:
        return None
    ref_part = ref_macro.split("|", 1)[0].strip().rstrip("/")
    return ref_part if ref_part and not ref_part.startswith("#") else None


def _format_telecom(telecoms: Optional[Sequence[Any]]) -> Optional[list[str]]:
    """Format a list of FHIR ContactPoint dicts into 'system|value|use' strings."""
    if not telecoms:
        return None
    formatted: list[str] = []
    for t in telecoms:
        if not isinstance(t, Mapping):
            continue
        sys_str = str(t.get("system") or "").strip()
        val_str = str(t.get("value") or "").strip()
        use_str = str(t.get("use") or "").strip()
        if not (sys_str or val_str):
            continue
        formatted.append(f"{sys_str}|{val_str}|{use_str}" if use_str else f"{sys_str}|{val_str}")
    return formatted if formatted else None


def _format_address(addr: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Format a single FHIR Address dict into a human-readable string."""
    if not isinstance(addr, Mapping):
        return None
    text = (addr.get("text") or "").strip()
    if text:
        return text
    parts: list[str] = []
    for line in addr.get("line") or []:
        if line and str(line).strip():
            parts.append(str(line).strip())
    for field in ("city", "state", "postalCode", "country"):
        val = addr.get(field)
        if val and str(val).strip():
            parts.append(str(val).strip())
    joined = ", ".join(parts)
    return joined if joined else None


def _format_addresses(address: Optional[Sequence[Any]]) -> Optional[list[str]]:
    """Format a list of FHIR Address dicts into human-readable strings."""
    if not address:
        return None
    formatted: list[str] = []
    for addr in address:
        formatted_addr = _format_address(addr)
        if formatted_addr:
            formatted.append(formatted_addr)
    return formatted if formatted else None


def _collect_referenced_org_loc_practitioners(context_data: Mapping[str, Any]) -> dict[str, str]:
    """Collect unique Location, Organization, and Practitioner fetch references from encounter context."""
    targets: dict[str, str] = {}

    def _register(
        ref_obj: Any,
        allowed_types: set[str],
        default_type: Optional[str] = None,
    ) -> None:
        if not isinstance(ref_obj, Mapping):
            return
        raw_ref = ref_obj.get("reference")
        if not isinstance(raw_ref, str) or not raw_ref.strip():
            return
        parsed = _parse_reference_macro(raw_ref.strip(), default_type=default_type)
        if not parsed:
            return
        res_type, res_id, _ = parsed
        if res_type not in allowed_types:
            return
        key = f"{res_type}/{res_id}"
        if key not in targets:
            clean_ref = raw_ref.strip()
            targets[key] = clean_ref if "/" in clean_ref else key

    enc = context_data.get("encounter")
    if isinstance(enc, Mapping):
        for loc in enc.get("location") or []:
            if isinstance(loc, Mapping):
                _register(loc.get("location"), {"Location"}, default_type="Location")
        _register(enc.get("serviceProvider"), {"Organization"}, default_type="Organization")
        for part in enc.get("participant") or []:
            if isinstance(part, Mapping):
                _register(part.get("individual"), {"Practitioner", "Organization"})

    pat = context_data.get("patient")
    if isinstance(pat, Mapping):
        _register(pat.get("managingOrganization"), {"Organization"}, default_type="Organization")

    for img in context_data.get("imaging_studies") or []:
        if isinstance(img, Mapping):
            _register(img.get("location"), {"Location"}, default_type="Location")

    for proc in context_data.get("procedures") or []:
        if isinstance(proc, Mapping):
            _register(proc.get("location"), {"Location"}, default_type="Location")
            for perf in proc.get("performer") or []:
                if isinstance(perf, Mapping):
                    _register(perf.get("actor"), {"Practitioner", "Organization"})
            _register(proc.get("recorder"), {"Practitioner", "Organization"})
            _register(proc.get("asserter"), {"Practitioner", "Organization"})

    for sr in context_data.get("serviceRequests") or []:
        if isinstance(sr, Mapping):
            _register(sr.get("requester"), {"Practitioner", "Organization"})

    for dr in context_data.get("diagnostic_reports") or []:
        if isinstance(dr, Mapping):
            for perf in dr.get("performer") or []:
                _register(perf, {"Practitioner", "Organization"})

    for obs in context_data.get("observations") or []:
        if isinstance(obs, Mapping):
            for perf in obs.get("performer") or []:
                _register(perf, {"Practitioner", "Organization"})

    return targets


def _format_human_names(names: Optional[Sequence[Mapping[str, Any]]]) -> Optional[list[str]]:
    """Format a list of FHIR HumanName dicts into human-readable strings."""
    if not names:
        return None
    formatted: list[str] = []
    for n in names:
        text = (n.get("text") or "").strip()
        if text:
            formatted.append(text)
            continue
        parts: list[str] = []
        for prefix in n.get("prefix") or []:
            if prefix:
                parts.append(str(prefix).strip())
        for given in n.get("given") or []:
            if given:
                parts.append(str(given).strip())
        family = (n.get("family") or "").strip()
        if family:
            parts.append(family)
        for suffix in n.get("suffix") or []:
            if suffix:
                parts.append(str(suffix).strip())
        joined = " ".join(p for p in parts if p)
        if joined:
            formatted.append(joined)
    return formatted if formatted else None


def patient_to_node(
    patient: Patient,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> FHIRPatientNode:
    """Convert a FHIR R4B Patient resource into a FHIRPatientNode."""
    raw = patient.model_dump(mode="json", exclude_none=True)
    raw_json = patient.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")
    active = raw.get("active")
    status = "active" if active is True else ("inactive" if active is False else raw.get("status"))
    return FHIRPatientNode(
        resource_id=res_id,
        status=status,
        resource=raw_json,
        identifiers=flatten_identifiers(raw.get("identifier")),
        identifierType=_extract_identifier_types(raw.get("identifier")),
        active=active,
        name=_format_human_names(raw.get("name")),
        gender=raw.get("gender"),
        birthDate=str(raw["birthDate"]) if raw.get("birthDate") is not None else None,
        managingOrganization=_extract_reference(raw.get("managingOrganization")),
        test_id=test_id,
        ActedBy=acted_by,
    )


def encounter_to_node(
    encounter: Encounter,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> EncounterNode:
    """Convert a FHIR R4B Encounter resource into an EncounterNode."""
    raw = encounter.model_dump(mode="json", exclude_none=True)
    raw_json = encounter.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")

    cls_dict = raw.get("class")
    class_macro: Optional[str] = None
    if isinstance(cls_dict, Mapping):
        class_macro = format_coding_macro(
            cls_dict.get("system"),
            cls_dict.get("code"),
            cls_dict.get("display"),
        )

    participants = raw.get("participant") or []
    part_types = flatten_codings([t for p in participants if isinstance(p, Mapping) for t in (p.get("type") or [])])
    part_starts: list[datetime] = []
    part_ends: list[datetime] = []
    part_individuals: list[str] = []
    for p in participants:
        if not isinstance(p, Mapping):
            continue
        p_period = p.get("period")
        if isinstance(p_period, Mapping):
            start_dt = _parse_fhir_datetime(p_period.get("start"))
            if start_dt is not None:
                part_starts.append(start_dt)
            end_dt = _parse_fhir_datetime(p_period.get("end"))
            if end_dt is not None:
                part_ends.append(end_dt)
        ind_ref = _extract_reference(p.get("individual"))
        if ind_ref:
            part_individuals.append(ind_ref)

    locations: list[str] = []
    for loc in raw.get("location") or []:
        if isinstance(loc, Mapping):
            loc_ref = _extract_reference(loc.get("location"))
            if loc_ref:
                locations.append(loc_ref)

    period = raw.get("period") if isinstance(raw.get("period"), Mapping) else {}
    period_start = _parse_fhir_datetime(period.get("start")) if period else None
    period_end = _parse_fhir_datetime(period.get("end")) if period else None

    return EncounterNode(
        resource_id=res_id,
        status=raw.get("status"),
        resource=raw_json,
        identifiers=flatten_identifiers(raw.get("identifier")),
        class_=class_macro,
        type=flatten_codings(raw.get("type")),
        subject=_extract_reference(raw.get("subject")),
        participantType=part_types if part_types else None,
        participantPeriodStart=part_starts if part_starts else None,
        participantPeriodEnd=part_ends if part_ends else None,
        participantIndividual=part_individuals if part_individuals else None,
        periodStart=period_start,
        periodEnd=period_end,
        location=locations if locations else None,
        serviceProvider=_extract_reference(raw.get("serviceProvider")),
        test_id=test_id,
        ActedBy=acted_by,
    )


def condition_to_node(
    condition: Condition,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> ConditionNode:
    """Convert a FHIR R4B Condition resource into a ConditionNode."""
    raw = condition.model_dump(mode="json", exclude_none=True)
    raw_json = condition.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")

    clin_status = flatten_codings(raw.get("clinicalStatus"))
    status_val: Optional[str] = raw.get("status")
    if not status_val and isinstance(raw.get("clinicalStatus"), Mapping):
        codings = raw["clinicalStatus"].get("coding") or []
        if codings and isinstance(codings[0], Mapping):
            status_val = codings[0].get("code")

    idents = flatten_identifiers(raw.get("identifier"))

    return ConditionNode(
        resource_id=res_id,
        status=status_val,
        resource=raw_json,
        identifiers=idents if idents else None,
        clinicalStatus=clin_status,
        verificationStatus=flatten_codings(raw.get("verificationStatus")),
        category=flatten_codings(raw.get("category")),
        code=flatten_codings(raw.get("code")),
        subject=_extract_reference(raw.get("subject")),
        encounter=_extract_reference(raw.get("encounter")),
        onsetDateTime=raw.get("onsetDateTime"),
        abatementDateTime=raw.get("abatementDateTime"),
        recordedDate=raw.get("recordedDate"),
        test_id=test_id,
        ActedBy=acted_by,
    )


def imaging_study_to_node(
    imaging_study: ImagingStudy,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> ImagingStudyNode:
    """Convert a FHIR R4B ImagingStudy resource into an ImagingStudyNode."""
    raw = imaging_study.model_dump(mode="json", exclude_none=True)
    raw_json = imaging_study.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")

    raw_identifiers = raw.get("identifier") or []
    ident_uses = [str(i["use"]) for i in raw_identifiers if isinstance(i, Mapping) and i.get("use")]

    study_uid: Optional[str] = None
    for ident in raw_identifiers:
        if not isinstance(ident, Mapping):
            continue
        val = str(ident.get("value") or "").strip()
        sys_val = str(ident.get("system") or "").strip()
        if val.startswith("urn:oid:"):
            study_uid = val.replace("urn:oid:", "").strip()
            break
        if sys_val in ("urn:dicom:uid", "urn:ietf:rfc:3986") and val:
            study_uid = val.replace("urn:oid:", "").strip()
            break

    proc_codes_raw = raw.get("procedureCode") or []
    proc_codings = flatten_codings(proc_codes_raw)
    proc_text: Optional[str] = None
    for pc in proc_codes_raw:
        if isinstance(pc, Mapping) and pc.get("text"):
            proc_text = str(pc["text"])
            break

    series_list = raw.get("series") or []
    series_uids: list[str] = []
    instance_uids: list[str] = []
    modalities_raw: list[Mapping[str, Any]] = []
    body_sites_raw: list[Mapping[str, Any]] = []
    series_started: list[Any] = []

    for s in series_list:
        if not isinstance(s, Mapping):
            continue
        s_uid = str(s.get("uid") or "").replace("urn:oid:", "").strip()
        if s_uid:
            series_uids.append(s_uid)
        if isinstance(s.get("modality"), Mapping):
            modalities_raw.append(s["modality"])
        if isinstance(s.get("bodySite"), Mapping):
            body_sites_raw.append(s["bodySite"])
        if s.get("started") is not None:
            series_started.append(s["started"])
        for inst in s.get("instance") or []:
            if isinstance(inst, Mapping):
                i_uid = str(inst.get("uid") or "").replace("urn:oid:", "").strip()
                if i_uid:
                    instance_uids.append(i_uid)

    body_sites = flatten_codings(body_sites_raw)

    return ImagingStudyNode(
        resource_id=res_id,
        status=raw.get("status"),
        resource=raw_json,
        identifiers=flatten_identifiers(raw_identifiers),
        identifierType=_extract_identifier_types(raw_identifiers),
        identifierUse=ident_uses if ident_uses else None,
        subject=_extract_reference(raw.get("subject")),
        encounter=_extract_reference(raw.get("encounter")),
        basedOn=_extract_references(raw.get("basedOn")),
        started=raw.get("started"),
        procedureCode=proc_codings if proc_codings else None,
        procedureCodeText=proc_text,
        location=_extract_reference(raw.get("location")),
        studyUid=study_uid,
        seriesUid=series_uids if series_uids else None,
        instanceUid=instance_uids if instance_uids else None,
        seriesModality=flatten_codings(modalities_raw),
        bodySite=body_sites if body_sites else None,
        seriesStarted=series_started if series_started else None,
        test_id=test_id,
        ActedBy=acted_by,
    )


def observation_to_node(
    observation: Observation,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> ObservationNode:
    """Convert a FHIR R4B Observation resource into an ObservationNode."""
    raw = observation.model_dump(mode="json", exclude_none=True)
    raw_json = observation.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")

    obs_codings = flatten_codings(raw.get("code"))
    codes: list[str] = []
    numeric_values: list[float] = []
    units: list[str] = []

    vq = raw.get("valueQuantity")
    if isinstance(vq, Mapping) and isinstance(vq.get("value"), (int, float)):
        primary_code = obs_codings[0] if obs_codings else ""
        unit_macro = format_coding_macro(
            vq.get("system"),
            vq.get("code") or vq.get("unit"),
            vq.get("unit"),
        )
        codes.append(primary_code)
        numeric_values.append(float(vq["value"]))
        units.append(unit_macro)

    for comp in raw.get("component") or []:
        if not isinstance(comp, Mapping):
            continue
        cvq = comp.get("valueQuantity")
        if isinstance(cvq, Mapping) and isinstance(cvq.get("value"), (int, float)):
            comp_codings = flatten_codings(comp.get("code"))
            comp_code = comp_codings[0] if comp_codings else (obs_codings[0] if obs_codings else "")
            comp_unit = format_coding_macro(
                cvq.get("system"),
                cvq.get("code") or cvq.get("unit"),
                cvq.get("unit"),
            )
            codes.append(comp_code)
            numeric_values.append(float(cvq["value"]))
            units.append(comp_unit)

    idents = flatten_identifiers(raw.get("identifier"))
    body_sites = flatten_codings(raw.get("bodySite"))
    text_val = raw.get("valueString") or (raw.get("code", {}) if isinstance(raw.get("code"), Mapping) else {}).get(
        "text"
    )

    return ObservationNode(
        resource_id=res_id,
        status=raw.get("status"),
        resource=raw_json,
        identifiers=idents if idents else None,
        basedOn=_extract_references(raw.get("basedOn")),
        encounter=_extract_reference(raw.get("encounter")),
        code=obs_codings,
        subject=_extract_reference(raw.get("subject")),
        performer=_extract_references(raw.get("performer")),
        codes=codes if codes else None,
        numericValues=numeric_values if numeric_values else None,
        units=units if units else None,
        bodySite=body_sites if body_sites else None,
        text=str(text_val) if text_val else None,
        test_id=test_id,
        ActedBy=acted_by,
    )


def diagnostic_report_to_node(
    report: DiagnosticReport,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> DiagnosticReportNode:
    """Convert a FHIR R4B DiagnosticReport resource into a DiagnosticReportNode."""
    raw = report.model_dump(mode="json", exclude_none=True)
    raw_json = report.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")

    raw_identifiers = raw.get("identifier") or []
    idents = flatten_identifiers(raw_identifiers)
    categories = flatten_codings(raw.get("category"))
    text_obj = raw.get("text") if isinstance(raw.get("text"), Mapping) else {}
    presented_data = [
        str(pf["data"]) for pf in (raw.get("presentedForm") or []) if isinstance(pf, Mapping) and pf.get("data")
    ]

    return DiagnosticReportNode(
        resource_id=res_id,
        status=raw.get("status"),
        resource=raw_json,
        identifiers=idents if idents else None,
        identifierType=_extract_identifier_types(raw_identifiers),
        basedOn=_extract_references(raw.get("basedOn")),
        imagingStudy=_extract_references(raw.get("imagingStudy")),
        category=categories if categories else None,
        code=flatten_codings(raw.get("code")),
        subject=_extract_reference(raw.get("subject")),
        encounter=_extract_reference(raw.get("encounter")),
        effectiveDateTime=raw.get("effectiveDateTime"),
        issued=raw.get("issued"),
        performer=_extract_references(raw.get("performer")),
        result=_extract_references(raw.get("result")),
        conclusion=raw.get("conclusion"),
        textStatus=text_obj.get("status") if text_obj else "",
        textDiv=text_obj.get("div") if text_obj else "",
        presentedFormData=presented_data if presented_data else None,
        test_id=test_id,
        ActedBy=acted_by,
    )


def procedure_to_node(
    procedure: Procedure,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> ProcedureNode:
    """Convert a FHIR R4B Procedure resource into a ProcedureNode."""
    raw = procedure.model_dump(mode="json", exclude_none=True)
    raw_json = procedure.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")

    raw_identifiers = raw.get("identifier") or []
    idents = flatten_identifiers(raw_identifiers)
    categories = flatten_codings(raw.get("category"))
    reason_codes = flatten_codings(raw.get("reasonCode"))
    body_sites = flatten_codings(raw.get("bodySite"))

    performed_dt = raw.get("performedDateTime")
    if performed_dt is None and isinstance(raw.get("performedPeriod"), Mapping):
        performed_dt = raw["performedPeriod"].get("start")
    performers: list[str] = []
    for p in raw.get("performer") or []:
        if isinstance(p, Mapping):
            actor_ref = _extract_reference(p.get("actor"))
            if actor_ref:
                performers.append(actor_ref)

    return ProcedureNode(
        resource_id=res_id,
        status=raw.get("status"),
        resource=raw_json,
        identifiers=idents if idents else None,
        identifierType=_extract_identifier_types(raw_identifiers),
        basedOn=_extract_references(raw.get("basedOn")),
        partOf=_extract_references(raw.get("partOf")),
        category=categories if categories else None,
        code=flatten_codings(raw.get("code")),
        subject=_extract_reference(raw.get("subject")),
        encounter=_extract_reference(raw.get("encounter")),
        performedDateTime=performed_dt,
        recorder=_extract_reference(raw.get("recorder")),
        asserter=_extract_reference(raw.get("asserter")),
        performer=performers if performers else None,
        location=_extract_reference(raw.get("location")),
        reasonCode=reason_codes if reason_codes else None,
        bodySite=body_sites if body_sites else None,
        report=_extract_references(raw.get("report")),
        test_id=test_id,
        ActedBy=acted_by,
    )


def service_request_to_node(
    service_request: ServiceRequest,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> ServiceRequestNode:
    """Convert a FHIR R4B ServiceRequest resource into a ServiceRequestNode."""
    raw = service_request.model_dump(mode="json", exclude_none=True)
    raw_json = service_request.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")

    raw_identifiers = raw.get("identifier") or []
    categories = flatten_codings(raw.get("category"))
    reason_codes = flatten_codings(raw.get("reasonCode"))
    body_sites_raw = raw.get("bodySite") or []
    body_sites = flatten_codings(body_sites_raw)
    body_site_text: Optional[str] = None
    for bs in body_sites_raw:
        if isinstance(bs, Mapping) and bs.get("text"):
            body_site_text = str(bs["text"])
            break

    code_obj = raw.get("code") if isinstance(raw.get("code"), Mapping) else {}
    occ_dt = raw.get("occurrenceDateTime")
    if occ_dt is None and isinstance(raw.get("occurrencePeriod"), Mapping):
        occ_dt = raw["occurrencePeriod"].get("start")

    return ServiceRequestNode(
        resource_id=res_id,
        status=raw.get("status"),
        resource=raw_json,
        identifiers=flatten_identifiers(raw_identifiers),
        identifierType=_extract_identifier_types(raw_identifiers),
        intent=raw.get("intent") or "order",
        category=categories if categories else None,
        priority=raw.get("priority"),
        code=flatten_codings(code_obj),
        codeText=code_obj.get("text") if code_obj else "",
        subject=_extract_reference(raw.get("subject")),
        encounter=_extract_reference(raw.get("encounter")),
        occurrenceDateTime=occ_dt,
        authoredOn=raw.get("authoredOn"),
        requester=_extract_reference(raw.get("requester")),
        reasonCode=reason_codes if reason_codes else None,
        bodySite=body_sites if body_sites else None,
        bodySiteText=body_site_text,
        patientInstruction=raw.get("patientInstruction"),
        supportingInfo=_extract_references(raw.get("supportingInfo")),
        test_id=test_id,
        ActedBy=acted_by,
    )


def location_to_node(
    location: Location,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> LocationNode:
    """Convert a FHIR R4B Location resource into a LocationNode."""
    raw = location.model_dump(mode="json", exclude_none=True)
    raw_json = location.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")
    raw_identifiers = raw.get("identifier") or []
    idents = flatten_identifiers(raw_identifiers)
    op_status = raw.get("operationalStatus")
    op_status_macro = (
        format_coding_macro(op_status.get("system"), op_status.get("code"), op_status.get("display"))
        if isinstance(op_status, Mapping)
        else None
    )
    loc_types = flatten_codings(raw.get("type"))
    phys_types = flatten_codings(raw.get("physicalType"))
    aliases = [str(a) for a in (raw.get("alias") or []) if a]

    return LocationNode(
        resource_id=res_id,
        status=raw.get("status"),
        resource=raw_json,
        identifiers=idents if idents else None,
        identifierType=_extract_identifier_types(raw_identifiers),
        operationalStatus=op_status_macro,
        name=raw.get("name"),
        alias=aliases if aliases else None,
        description=raw.get("description"),
        mode=raw.get("mode"),
        type=loc_types if loc_types else None,
        physicalType=phys_types[0] if phys_types else None,
        telecom=_format_telecom(raw.get("telecom")),
        address=_format_address(raw.get("address")),
        managingOrganization=_extract_reference(raw.get("managingOrganization")),
        partOf=_extract_reference(raw.get("partOf")),
        test_id=test_id,
        ActedBy=acted_by,
    )


def organization_to_node(
    organization: Organization,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> OrganizationNode:
    """Convert a FHIR R4B Organization resource into an OrganizationNode."""
    # noinspection DuplicatedCode
    raw = organization.model_dump(mode="json", exclude_none=True)
    raw_json = organization.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")
    raw_identifiers = raw.get("identifier") or []
    idents = flatten_identifiers(raw_identifiers)
    active = raw.get("active")
    status = "active" if active is True else ("inactive" if active is False else raw.get("status"))
    org_types = flatten_codings(raw.get("type"))
    aliases = [str(a) for a in (raw.get("alias") or []) if a]

    return OrganizationNode(
        resource_id=res_id,
        status=status,
        resource=raw_json,
        identifiers=idents if idents else None,
        identifierType=_extract_identifier_types(raw_identifiers),
        active=active,
        type=org_types if org_types else None,
        name=raw.get("name"),
        alias=aliases if aliases else None,
        telecom=_format_telecom(raw.get("telecom")),
        address=_format_addresses(raw.get("address")),
        partOf=_extract_reference(raw.get("partOf")),
        test_id=test_id,
        ActedBy=acted_by,
    )


def practitioner_to_node(
    practitioner: Practitioner,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> PractitionerNode:
    """Convert a FHIR R4B Practitioner resource into a PractitionerNode."""
    # noinspection DuplicatedCode
    raw = practitioner.model_dump(mode="json", exclude_none=True)
    raw_json = practitioner.model_dump_json(exclude_none=True)
    res_id = str(raw.get("id") or "")
    raw_identifiers = raw.get("identifier") or []
    idents = flatten_identifiers(raw_identifiers)
    active = raw.get("active")
    status = "active" if active is True else ("inactive" if active is False else raw.get("status"))

    qualifications = raw.get("qualification") or []
    qual_codes = flatten_codings(
        [q["code"] for q in qualifications if isinstance(q, Mapping) and isinstance(q.get("code"), Mapping)]
    )
    qual_issuers: list[str] = []
    for q in qualifications:
        if isinstance(q, Mapping):
            issuer_ref = _extract_reference(q.get("issuer"))
            if issuer_ref:
                qual_issuers.append(issuer_ref)
    comms = flatten_codings(raw.get("communication"))

    return PractitionerNode(
        resource_id=res_id,
        status=status,
        resource=raw_json,
        identifiers=idents if idents else None,
        identifierType=_extract_identifier_types(raw_identifiers),
        active=active,
        name=_format_human_names(raw.get("name")),
        telecom=_format_telecom(raw.get("telecom")),
        address=_format_addresses(raw.get("address")),
        gender=raw.get("gender"),
        birthDate=str(raw["birthDate"]) if raw.get("birthDate") is not None else None,
        qualificationCode=qual_codes if qual_codes else None,
        qualificationIssuer=qual_issuers if qual_issuers else None,
        communication=comms if comms else None,
        test_id=test_id,
        ActedBy=acted_by,
    )


def reference_to_location_node(
    resource_id: str,
    display: Optional[str] = None,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> LocationNode:
    """Synthesize a stub LocationNode from a FHIR Reference element."""
    stub_payload: dict[str, Any] = {"resourceType": "Location", "id": resource_id}
    if display:
        stub_payload["name"] = display
    return LocationNode(
        resource_id=resource_id,
        resource=json.dumps(stub_payload, separators=(",", ":")),
        name=display or None,
        test_id=test_id,
        ActedBy=acted_by,
    )


def reference_to_organization_node(
    resource_id: str,
    display: Optional[str] = None,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> OrganizationNode:
    """Synthesize a stub OrganizationNode from a FHIR Reference element."""
    stub_payload: dict[str, Any] = {"resourceType": "Organization", "id": resource_id}
    if display:
        stub_payload["name"] = display
    return OrganizationNode(
        resource_id=resource_id,
        resource=json.dumps(stub_payload, separators=(",", ":")),
        name=display or None,
        test_id=test_id,
        ActedBy=acted_by,
    )


def reference_to_practitioner_node(
    resource_id: str,
    display: Optional[str] = None,
    test_id: Optional[str] = None,
    acted_by: str = "system",
) -> PractitionerNode:
    """Synthesize a stub PractitionerNode from a FHIR Reference element."""
    stub_payload: dict[str, Any] = {"resourceType": "Practitioner", "id": resource_id}
    if display:
        stub_payload["name"] = [{"text": display}]
    return PractitionerNode(
        resource_id=resource_id,
        resource=json.dumps(stub_payload, separators=(",", ":")),
        name=[display] if display else None,
        test_id=test_id,
        ActedBy=acted_by,
    )


class FHIRBatchFetcher:
    """Handles low-level async HTTP requests and concurrent batch queries against FHIR R4 server."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        client: Optional[httpx.AsyncClient] = None,
        timeout: float = 30.0,
    ) -> None:
        if base_url is not None:
            self.base_url = base_url.rstrip("/")
        else:
            settings = get_settings()
            self.base_url = (getattr(settings, "FHIR_BASE_URL", "") or "").rstrip("/")
        self._custom_client: Optional[httpx.AsyncClient] = client
        self._client: Optional[httpx.AsyncClient] = client
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._timeout: float = timeout

    @property
    def client(self) -> httpx.AsyncClient | None:
        if self._custom_client is not None:
            return self._custom_client

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if self._client is None or self._client.is_closed or self._loop != current_loop:
            self._client = httpx.AsyncClient(timeout=self._timeout)
            self._loop = current_loop

        return self._client

    @client.setter
    def client(self, client: Optional[httpx.AsyncClient]) -> None:
        self._custom_client = client
        self._client = client

    async def close(self) -> None:
        """Close the underlying HTTP client if opened."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
            self._loop = None

    async def __aenter__(self) -> FHIRBatchFetcher:
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    async def fetch_resource_bundle(self, path: str, params: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        """Fetch a FHIR searchset bundle and return the list of resource dicts."""
        if not self.base_url:
            logger.warning("FHIR base URL is not configured")
            return []

        url = f"{self.base_url}/{path.lstrip('/')}"
        # noinspection unresolved-references
        resp = await self.client.get(url, params=params)
        if not resp:
            return []
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        bundle = resp.json()
        if not isinstance(bundle, dict):
            return []
        return [
            entry["resource"]
            for entry in bundle.get("entry", [])
            if isinstance(entry, dict) and "resource" in entry and isinstance(entry["resource"], dict)
        ]

    async def fetch_by_reference(self, reference: str) -> Optional[dict[str, Any]]:
        """Fetch a single resource by its reference string or full URL."""
        if not reference or not self.base_url:
            return None

        ref = reference.strip()
        if ref.startswith("http://") or ref.startswith("https://"):
            url = ref
        else:
            url = f"{self.base_url}/{ref.lstrip('/')}"
        # noinspection unresolved-references
        resp = await self.client.get(url) if self.client else None
        if resp:
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, dict) else None
        else:
            logger.error(f"Failed to fetch resource: {url} response")
            return None

    async def fetch_resource(self, resource_type: str, resource_id: str) -> Optional[dict[str, Any]]:
        """Fetch a single resource by its resource type and ID."""
        clean_id = resource_id.strip("/").split("/")[-1]
        clean_type = resource_type.strip("/")
        return await self.fetch_by_reference(f"{clean_type}/{clean_id}")

    async def fetch_encounter_graph(self, encounter: Union[Encounter, dict[str, Any]]) -> EncounterContext:
        """Concurrently fetch all resources related to an Encounter."""
        if isinstance(encounter, Encounter):
            enc_id = getattr(encounter, "id", None)
            subject = getattr(encounter, "subject", None) or None
            patient_ref = subject.reference if subject else None
            enc_dict = encounter.model_dump(mode="json", exclude_none=True)
        elif isinstance(encounter, dict):
            enc_id = encounter.get("id")
            subject = encounter.get("subject")
            patient_ref = subject.get("reference") if isinstance(subject, dict) else None
            enc_dict = encounter
        else:
            raise ValueError(f"Unsupported encounter type: {type(encounter)}")

        if not enc_id:
            raise ValueError("Encounter must have a valid 'id' to fetch related graph")

        tasks: dict[str, Any] = {
            "conditions": self.fetch_resource_bundle("Condition", {"encounter": enc_id}),
            "diagnostic_reports": self.fetch_resource_bundle("DiagnosticReport", {"encounter": enc_id}),
            "imaging_studies": self.fetch_resource_bundle("ImagingStudy", {"encounter": enc_id}),
            "observations": self.fetch_resource_bundle("Observation", {"encounter": enc_id}),
            "procedures": self.fetch_resource_bundle("Procedure", {"encounter": enc_id}),
            "serviceRequests": self.fetch_resource_bundle("ServiceRequest", {"encounter": enc_id}),
        }

        if patient_ref:
            tasks["patient"] = self.fetch_by_reference(patient_ref)

        task_keys = list(tasks.keys())
        task_coroutines = list(tasks.values())

        results = await asyncio.gather(*task_coroutines, return_exceptions=True)

        context_data: dict[str, Any] = {
            "encounter": enc_dict,
            "patient": None,
            "conditions": [],
            "diagnostic_reports": [],
            "imaging_studies": [],
            "observations": [],
            "procedures": [],
            "serviceRequests": [],
            "locations": [],
            "organizations": [],
            "practitioners": [],
        }
        errors: list[str] = []

        for key, res in zip(task_keys, results):
            if isinstance(res, Exception):
                errors.append(f"Failed to fetch {key}: {res}")
            else:
                context_data[key] = res

        ref_targets = _collect_referenced_org_loc_practitioners(context_data)
        if ref_targets:
            ref_keys = list(ref_targets.keys())
            ref_results = await asyncio.gather(
                *(self.fetch_by_reference(ref_targets[k]) for k in ref_keys),
                return_exceptions=True,
            )
            type_to_bucket = {
                "Location": "locations",
                "Organization": "organizations",
                "Practitioner": "practitioners",
            }
            for key, res in zip(ref_keys, ref_results):
                if isinstance(res, Exception):
                    errors.append(f"Failed to fetch {key}: {res}")
                elif isinstance(res, dict):
                    expected_type = key.split("/", 1)[0]
                    actual_type = res.get("resourceType") or expected_type
                    bucket = type_to_bucket.get(actual_type)
                    if bucket:
                        context_data[bucket].append(res)

        return EncounterContext(**context_data, errors=errors)


class FhirService:
    """High-level FHIR domain service for DICOM and clinical encounter workflows."""

    def __init__(
        self,
        fetcher: Optional[FHIRBatchFetcher] = None,
        client: Optional[Neo4jClient] = None,
        graph_svc: Optional[GraphService] = None,
    ) -> None:
        self.fetcher: FHIRBatchFetcher = fetcher if fetcher is not None else FHIRBatchFetcher()
        self.client: Neo4jClient = client if client is not None else neo4j_client
        self.graph_service: GraphService = graph_svc if graph_svc is not None else graph_service

    async def fetch_imaging_studies(self, study_uid: str) -> list[ImagingStudy]:
        """Fetch all ImagingStudies matching a DICOM Study Instance UID or FHIR ID."""
        if not study_uid:
            return []

        bare_uid = study_uid.replace("urn:oid:", "").strip()
        search_val = f"{bare_uid},urn:oid:{bare_uid}"

        bundle = await self.fetcher.fetch_resource_bundle("ImagingStudy", {"identifier": search_val})
        if not bundle:
            # Fallback to direct ID search if identifier query returned nothing
            bundle = await self.fetcher.fetch_resource_bundle("ImagingStudy", {"_id": bare_uid})

        return [ImagingStudy.model_validate(r) for r in bundle]

    async def fetch_imaging_study(self, study_uid: str) -> Optional[ImagingStudy]:
        """Fetch an ImagingStudy by DICOM Study Instance UID or FHIR ID."""
        studies = await self.fetch_imaging_studies(study_uid)
        return studies[0] if studies else None

    async def fetch_encounter(self, encounter_id: str) -> Optional[Encounter]:
        """Fetch an Encounter resource by ID."""
        if not encounter_id:
            return None

        clean_id = encounter_id.strip("/").split("/")[-1]
        bundle = await self.fetcher.fetch_resource_bundle("Encounter", {"_id": clean_id})
        if not bundle:
            return None

        return Encounter.model_validate(bundle[0])

    async def fetch_patient(self, patient_id_or_ref: str) -> Optional[Patient]:
        """Fetch a Patient resource by ID or reference string."""
        if not patient_id_or_ref:
            return None

        data = await self.fetcher.fetch_by_reference(patient_id_or_ref)
        if not data:
            return None

        return Patient.model_validate(data)

    async def fetch_enc_diagnostic_reports(self, encounter_id: str) -> list[DiagnosticReport]:
        """Fetch all DiagnosticReports associated with an encounter."""
        if not encounter_id:
            return []

        clean_id = encounter_id.strip("/").split("/")[-1]
        bundle = await self.fetcher.fetch_resource_bundle("DiagnosticReport", {"encounter": clean_id})
        return [DiagnosticReport.model_validate(r) for r in bundle]

    async def fetch_enc_diagnostic_report(self, encounter_id: str) -> Optional[DiagnosticReport]:
        """Fetch the primary DiagnosticReport associated with an encounter."""
        reports = await self.fetch_enc_diagnostic_reports(encounter_id)
        return reports[0] if reports else None

    async def fetch_enc_relevant_resources(self, enc: Union[Encounter, str]) -> EncRelevantResources:
        """Fetch all relevant resources for an encounter graph."""
        if isinstance(enc, str):
            encounter_obj = await self.fetch_encounter(enc)
            if encounter_obj is None:
                raise ValueError(f"Encounter not found for ID: {enc}")
            enc = encounter_obj

        resources = await self.fetcher.fetch_encounter_graph(encounter=enc)

        patient_obj: Optional[Patient] = None
        if resources.patient:
            try:
                patient_obj = Patient.model_validate(resources.patient)
            except Exception as e:
                logger.warning("failed_to_validate_patient", error=str(e))

        conditions = [Condition.model_validate(z) for z in resources.conditions]
        diagnostic_reports = [DiagnosticReport.model_validate(z) for z in resources.diagnostic_reports]
        imaging_studies = [ImagingStudy.model_validate(z) for z in resources.imaging_studies]
        observations = [Observation.model_validate(z) for z in resources.observations]
        procedures = [Procedure.model_validate(z) for z in resources.procedures]
        service_requests = [ServiceRequest.model_validate(z) for z in resources.serviceRequests]

        locations: list[Location] = []
        for raw_loc in resources.locations:
            try:
                locations.append(Location.model_validate(raw_loc))
            except Exception as e:
                logger.warning("failed_to_validate_location", error=str(e))

        organizations: list[Organization] = []
        for raw_org in resources.organizations:
            try:
                organizations.append(Organization.model_validate(raw_org))
            except Exception as e:
                logger.warning("failed_to_validate_organization", error=str(e))

        practitioners: list[Practitioner] = []
        for raw_practitioner in resources.practitioners:
            try:
                practitioners.append(Practitioner.model_validate(raw_practitioner))
            except Exception as e:
                logger.warning("failed_to_validate_practitioner", error=str(e))

        return EncRelevantResources(
            encounter=enc,
            patient=patient_obj,
            conditions=conditions,
            diagnostic_reports=diagnostic_reports,
            imaging_studies=imaging_studies,
            observations=observations,
            procedures=procedures,
            serviceRequests=service_requests,
            locations=locations,
            organizations=organizations,
            practitioners=practitioners,
            errors=resources.errors,
        )

    async def fetch_relevant_resources_of_study(
        self,
        study_uid: str,
        accession_number: Optional[str] = None,
        accession_system: Optional[str] = None,
    ) -> EncRelevantResources:
        """Fetch all relevant clinical resources for an Encounter associated with a DICOM study UID.

        Falls back to searching ``ServiceRequest`` by ``accession_number`` (optionally scoped
        with ``accession_system``) when no ``ImagingStudy`` exists yet for ``study_uid``.
        """
        clean_study_uid = (study_uid or "").strip()
        clean_acc = (accession_number or "").strip()
        clean_acc_sys = (accession_system or "").strip()

        if not clean_study_uid and not clean_acc:
            return EncRelevantResources(errors=["failed_to_fetch_imaging_study: empty study_uid"])

        errors: list[str] = []
        imaging_studies: list[ImagingStudy] = []
        if clean_study_uid:
            imaging_studies = await self.fetch_imaging_studies(study_uid=clean_study_uid)

        if not imaging_studies:
            if clean_study_uid:
                errors.append(f"failed_to_fetch_imaging_study: {clean_study_uid}")
            if not clean_acc:
                return EncRelevantResources(errors=errors)

            # Fallback: search ServiceRequest by accession number when ImagingStudy is absent.
            acc_search_val = f"{clean_acc},{clean_acc_sys}|{clean_acc}" if clean_acc_sys else clean_acc
            sr_bundle = await self.fetcher.fetch_resource_bundle("ServiceRequest", {"identifier": acc_search_val})
            matched_srs = [ServiceRequest.model_validate(r) for r in sr_bundle]
            if not matched_srs:
                errors.append(f"failed_to_fetch_service_request_by_accession: {clean_acc}")
                return EncRelevantResources(errors=errors)

            sr_enc_id: Optional[str] = None
            patient_ref: Optional[str] = None
            for sr in matched_srs:
                enc_ref = getattr(sr, "encounter", None)
                if not sr_enc_id and enc_ref is not None:
                    raw_enc_ref = getattr(enc_ref, "reference", None)
                    if raw_enc_ref:
                        sr_enc_id = raw_enc_ref.strip("/").split("/")[-1]
                    elif getattr(enc_ref, "id", None):
                        sr_enc_id = str(enc_ref.id).strip() or None
                subj_ref = getattr(sr, "subject", None)
                if not patient_ref and subj_ref is not None and getattr(subj_ref, "reference", None):
                    patient_ref = str(subj_ref.reference).strip() or None

            if not sr_enc_id:
                errors.append(f"failed_to_fetch_encounter_ref_from_service_request: {clean_acc}")
                patient_obj = await self.fetch_patient(patient_ref) if patient_ref else None
                return EncRelevantResources(patient=patient_obj, serviceRequests=matched_srs, errors=errors)

            encounter = await self.fetch_encounter(encounter_id=sr_enc_id)
            if not encounter:
                errors.append(f"failed_to_fetch_encounter: {sr_enc_id}")
                patient_obj = await self.fetch_patient(patient_ref) if patient_ref else None
                return EncRelevantResources(patient=patient_obj, serviceRequests=matched_srs, errors=errors)

            result = await self.fetch_enc_relevant_resources(enc=encounter)
            if errors:
                result.errors = errors + result.errors
            existing_sr_ids = {getattr(s, "id", None) for s in result.serviceRequests}
            for sr in matched_srs:
                if getattr(sr, "id", None) not in existing_sr_ids:
                    result.serviceRequests.append(sr)
            return result

        count = len(imaging_studies)
        if count != 1:
            errors.append(f"{count} imaging studies, expected 1: {clean_study_uid}")

        imaging: ImagingStudy = imaging_studies[0]
        enc_id: Optional[str] = None
        if getattr(imaging, "encounter", None):
            if getattr(imaging.encounter, "reference", None):
                if imaging.encounter and imaging.encounter.reference:
                    enc_id = imaging.encounter.reference.strip("/").split("/")[-1]
            elif getattr(imaging.encounter, "id", None):
                enc_id = imaging.encounter.id if imaging.encounter else None

        if not enc_id:
            errors.append(f"failed_to_fetch_encounter ref: {clean_study_uid}")
            return EncRelevantResources(imaging_studies=imaging_studies, errors=errors)

        encounter = await self.fetch_encounter(encounter_id=enc_id)
        if not encounter:
            errors.append(f"failed_to_fetch_encounter: {enc_id}")
            return EncRelevantResources(imaging_studies=imaging_studies, errors=errors)

        result = await self.fetch_enc_relevant_resources(enc=encounter)
        if errors:
            result.errors = errors + result.errors

        # Ensure the fetched imaging studies are present in result.imaging_studies
        existing_ids = {getattr(s, "id", None) for s in result.imaging_studies}
        for st in imaging_studies:
            if getattr(st, "id", None) not in existing_ids:
                result.imaging_studies.append(st)

        return result

    ORU_ALLOWED_DIAGNOSTIC_REPORT_STATUSES: frozenset[str] = frozenset({"preliminary", "final", "corrected"})

    async def fetch_oru_resources_by_accession(
        self,
        accession_number: str,
        accession_system: Optional[str] = None,
        allowed_report_statuses: Optional[frozenset[str]] = None,
    ) -> EncRelevantResources:
        """Fetch Encounter, Condition, and DiagnosticReport resources triggered by an ORU^R01 accession number.

        Looks up ServiceRequest by accession_number (optionally scoped by accession_system),
        resolves the linked Encounter (logging whether Encounter.status == 'finished'),
        and concurrently fetches only Condition and DiagnosticReport resources.
        DiagnosticReport resources are filtered to preliminary/final/corrected by default.
        """
        clean_acc = (accession_number or "").strip()
        clean_acc_sys = (accession_system or "").strip()
        status_allowlist = (
            frozenset(s.strip().lower() for s in allowed_report_statuses)
            if allowed_report_statuses is not None
            else self.ORU_ALLOWED_DIAGNOSTIC_REPORT_STATUSES
        )

        if not clean_acc:
            return EncRelevantResources(errors=["failed_to_fetch_oru_resources: empty accession_number"])

        errors: list[str] = []
        acc_search_val = f"{clean_acc},{clean_acc_sys}|{clean_acc}" if clean_acc_sys else clean_acc
        sr_bundle = await self.fetcher.fetch_resource_bundle("ServiceRequest", {"identifier": acc_search_val})
        matched_srs = [ServiceRequest.model_validate(r) for r in sr_bundle]
        if not matched_srs:
            errors.append(f"failed_to_fetch_service_request_by_accession: {clean_acc}")
            return EncRelevantResources(errors=errors)

        enc_id: Optional[str] = None
        sr_ids: list[str] = []
        for sr in matched_srs:
            sr_id = getattr(sr, "id", None)
            if sr_id:
                sr_ids.append(str(sr_id))
            enc_ref = getattr(sr, "encounter", None)
            if not enc_id and enc_ref is not None:
                raw_enc_ref = getattr(enc_ref, "reference", None)
                if raw_enc_ref:
                    enc_id = raw_enc_ref.strip("/").split("/")[-1]
                elif getattr(enc_ref, "id", None):
                    enc_id = str(enc_ref.id).strip() or None

        encounter: Optional[Encounter] = None
        if enc_id:
            encounter = await self.fetch_encounter(encounter_id=enc_id)
            if not encounter:
                errors.append(f"failed_to_fetch_encounter: {enc_id}")
        else:
            errors.append(f"failed_to_fetch_encounter_ref_from_service_request: {clean_acc}")

        tasks: dict[str, Any] = {}
        if enc_id:
            tasks["conditions"] = self.fetcher.fetch_resource_bundle("Condition", {"encounter": enc_id})
            tasks["diagnostic_reports_by_enc"] = self.fetcher.fetch_resource_bundle(
                "DiagnosticReport", {"encounter": enc_id}
            )
        for sr_id in sr_ids:
            tasks[f"diagnostic_reports_by_sr:{sr_id}"] = self.fetcher.fetch_resource_bundle(
                "DiagnosticReport", {"based-on": f"ServiceRequest/{sr_id}"}
            )

        conditions: list[Condition] = []
        raw_reports: dict[str, dict[str, Any]] = {}
        if tasks:
            keys = list(tasks.keys())
            results = await asyncio.gather(*tasks.values(), return_exceptions=True)
            for key, res in zip(keys, results):
                if isinstance(res, Exception):
                    errors.append(f"Failed to fetch {key}: {res}")
                    continue
                if key == "conditions":
                    for item in res:
                        try:
                            conditions.append(Condition.model_validate(item))
                        except Exception as e:
                            logger.warning("failed_to_validate_condition", error=str(e))
                else:
                    for item in res:
                        rid = str(item.get("id") or "")
                        if rid and rid not in raw_reports:
                            raw_reports[rid] = item

        diagnostic_reports: list[DiagnosticReport] = []
        for rid, raw_dr in raw_reports.items():
            try:
                dr = DiagnosticReport.model_validate(raw_dr)
            except Exception as e:
                logger.warning("failed_to_validate_diagnostic_report", report_id=rid, error=str(e))
                continue
            dr_status = (getattr(dr, "status", None) or "").strip().lower()
            if dr_status in status_allowlist:
                diagnostic_reports.append(dr)
            else:
                logger.info(
                    "oru_diagnostic_report_skipped_status",
                    accession_number=clean_acc,
                    report_id=rid,
                    status=dr_status,
                )

        if encounter is not None:
            enc_status = (getattr(encounter, "status", None) or "").strip().lower()
            logger.info(
                "oru_encounter_status_evaluated",
                accession_number=clean_acc,
                encounter_id=getattr(encounter, "id", None),
                encounter_status=enc_status,
                encounter_completed=(enc_status == "finished"),
                conditions_count=len(conditions),
                diagnostic_reports_count=len(diagnostic_reports),
            )

        return EncRelevantResources(
            encounter=encounter,
            conditions=conditions,
            diagnostic_reports=diagnostic_reports,
            errors=errors,
        )

    # -------------------------------------------------------------------------
    # Graph Conversion, Safe Upsert & Cleanup
    # -------------------------------------------------------------------------

    def _convert_relevant_resources_internal(
        self,
        resources: EncRelevantResources,
        test_id: Optional[str] = None,
        acted_by: str = "system",
    ) -> tuple[list[FHIRDomainResourceNode], list[AuditableRelation], set[str]]:
        """Convert EncRelevantResources into nodes, intra-FHIR relations, and reference-stub node IDs."""
        nodes: list[FHIRDomainResourceNode] = []
        patient_map: dict[str, FHIRPatientNode] = {}
        encounter_map: dict[str, EncounterNode] = {}
        condition_map: dict[str, ConditionNode] = {}
        imaging_study_map: dict[str, ImagingStudyNode] = {}
        observation_map: dict[str, ObservationNode] = {}
        diagnostic_report_map: dict[str, DiagnosticReportNode] = {}
        procedure_map: dict[str, ProcedureNode] = {}
        service_request_map: dict[str, ServiceRequestNode] = {}
        location_map: dict[str, LocationNode] = {}
        organization_map: dict[str, OrganizationNode] = {}
        practitioner_map: dict[str, PractitionerNode] = {}
        stub_node_ids: set[str] = set()

        if resources.patient is not None and getattr(resources.patient, "id", None):
            p_node = patient_to_node(resources.patient, test_id=test_id, acted_by=acted_by)
            patient_map[f"Patient/{p_node.resource_id}"] = p_node
            nodes.append(p_node)

        if resources.encounter is not None and getattr(resources.encounter, "id", None):
            e_node = encounter_to_node(resources.encounter, test_id=test_id, acted_by=acted_by)
            encounter_map[f"Encounter/{e_node.resource_id}"] = e_node
            nodes.append(e_node)

        for cond in resources.conditions:
            if not getattr(cond, "id", None):
                continue
            c_node = condition_to_node(cond, test_id=test_id, acted_by=acted_by)
            key = f"Condition/{c_node.resource_id}"
            if key not in condition_map:
                condition_map[key] = c_node
                nodes.append(c_node)

        for sr in resources.serviceRequests:
            if not getattr(sr, "id", None):
                continue
            sr_node = service_request_to_node(sr, test_id=test_id, acted_by=acted_by)
            key = f"ServiceRequest/{sr_node.resource_id}"
            if key not in service_request_map:
                service_request_map[key] = sr_node
                nodes.append(sr_node)

        for img in resources.imaging_studies:
            if not getattr(img, "id", None):
                continue
            is_node = imaging_study_to_node(img, test_id=test_id, acted_by=acted_by)
            key = f"ImagingStudy/{is_node.resource_id}"
            if key not in imaging_study_map:
                imaging_study_map[key] = is_node
                nodes.append(is_node)

        for obs in resources.observations:
            if not getattr(obs, "id", None):
                continue
            obs_node = observation_to_node(obs, test_id=test_id, acted_by=acted_by)
            key = f"Observation/{obs_node.resource_id}"
            if key not in observation_map:
                observation_map[key] = obs_node
                nodes.append(obs_node)

        for dr in resources.diagnostic_reports:
            if not getattr(dr, "id", None):
                continue
            dr_node = diagnostic_report_to_node(dr, test_id=test_id, acted_by=acted_by)
            key = f"DiagnosticReport/{dr_node.resource_id}"
            if key not in diagnostic_report_map:
                diagnostic_report_map[key] = dr_node
                nodes.append(dr_node)

        for proc in resources.procedures:
            if not getattr(proc, "id", None):
                continue
            proc_node = procedure_to_node(proc, test_id=test_id, acted_by=acted_by)
            key = f"Procedure/{proc_node.resource_id}"
            if key not in procedure_map:
                procedure_map[key] = proc_node
                nodes.append(proc_node)

        for loc in resources.locations:
            if not getattr(loc, "id", None):
                continue
            loc_node = location_to_node(loc, test_id=test_id, acted_by=acted_by)
            key = f"Location/{loc_node.resource_id}"
            if key not in location_map:
                location_map[key] = loc_node
                nodes.append(loc_node)

        for org in resources.organizations:
            if not getattr(org, "id", None):
                continue
            org_node = organization_to_node(org, test_id=test_id, acted_by=acted_by)
            key = f"Organization/{org_node.resource_id}"
            if key not in organization_map:
                organization_map[key] = org_node
                nodes.append(org_node)

        for practitioner in resources.practitioners:
            if not getattr(practitioner, "id", None):
                continue
            practitioner_node = practitioner_to_node(practitioner, test_id=test_id, acted_by=acted_by)
            key = f"Practitioner/{practitioner_node.resource_id}"
            if key not in practitioner_map:
                practitioner_map[key] = practitioner_node
                nodes.append(practitioner_node)

        relations: list[AuditableRelation] = []
        seen_rel_ids: set[str] = set()

        def _add_rel(rel: AuditableRelation) -> None:
            if rel.id not in seen_rel_ids:
                seen_rel_ids.add(rel.id)
                relations.append(rel)

        def _ensure_referenced_node(
            ref_macro: Optional[str],
            allowed_types: set[str],
            default_type: Optional[str] = None,
        ) -> Optional[FHIRDomainResourceNode]:
            parsed = _parse_reference_macro(ref_macro, default_type=default_type)
            if not parsed:
                return None
            res_type, res_id, display = parsed
            if res_type not in allowed_types:
                return None
            key2 = f"{res_type}/{res_id}"

            if res_type == "Location":
                existing_loc = location_map.get(key2)
                if existing_loc is not None:
                    if display and not existing_loc.name:
                        existing_loc.name = display
                        if existing_loc.id in stub_node_ids:
                            existing_loc.resource = json.dumps(
                                {"resourceType": "Location", "id": res_id, "name": display},
                                separators=(",", ":"),
                            )
                    return existing_loc
                loc_stub = reference_to_location_node(res_id, display=display, test_id=test_id, acted_by=acted_by)
                location_map[key2] = loc_stub
                stub_node_ids.add(loc_stub.id)
                nodes.append(loc_stub)
                return loc_stub

            if res_type == "Organization":
                existing_org = organization_map.get(key2)
                if existing_org is not None:
                    if display and not existing_org.name:
                        existing_org.name = display
                        if existing_org.id in stub_node_ids:
                            existing_org.resource = json.dumps(
                                {"resourceType": "Organization", "id": res_id, "name": display},
                                separators=(",", ":"),
                            )
                    return existing_org
                org_stub = reference_to_organization_node(res_id, display=display, test_id=test_id, acted_by=acted_by)
                organization_map[key2] = org_stub
                stub_node_ids.add(org_stub.id)
                nodes.append(org_stub)
                return org_stub

            if res_type == "Practitioner":
                existing_practitioner = practitioner_map.get(key2)
                if existing_practitioner is not None:
                    if display and not existing_practitioner.name:
                        existing_practitioner.name = [display]
                        if existing_practitioner.id in stub_node_ids:
                            existing_practitioner.resource = json.dumps(
                                {"resourceType": "Practitioner", "id": res_id, "name": [{"text": display}]},
                                separators=(",", ":"),
                            )
                    return existing_practitioner
                practitioner_stub = reference_to_practitioner_node(
                    res_id, display=display, test_id=test_id, acted_by=acted_by
                )
                practitioner_map[key2] = practitioner_stub
                stub_node_ids.add(practitioner_stub.id)
                nodes.append(practitioner_stub)
                return practitioner_stub

            return None

        # 1. (:SUBJECT) -> (:FHIR_Patient)
        subject_sources: list[FHIRDomainResourceNode] = [
            *encounter_map.values(),
            *service_request_map.values(),
            *diagnostic_report_map.values(),
            *imaging_study_map.values(),
            *condition_map.values(),
            *observation_map.values(),
            *procedure_map.values(),
        ]
        for src in subject_sources:
            subj_ref = _normalize_reference_target(getattr(src, "subject", None), "Patient")
            if subj_ref and subj_ref in patient_map:
                _add_rel(
                    SubjectRelation(
                        start_node_id=src.id,
                        end_node_id=patient_map[subj_ref].id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )

        # 2. (:PERFORMED_IN) -> (:Encounter)
        performed_in_sources: list[FHIRDomainResourceNode] = [
            *imaging_study_map.values(),
            *procedure_map.values(),
            *observation_map.values(),
            *diagnostic_report_map.values(),
            *service_request_map.values(),
        ]
        for src in performed_in_sources:
            enc_ref = _normalize_reference_target(getattr(src, "encounter", None), "Encounter")
            if enc_ref and enc_ref in encounter_map:
                _add_rel(
                    PerformedInRelation(
                        start_node_id=src.id,
                        end_node_id=encounter_map[enc_ref].id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )

        # 3. (:Condition)-[:HAS_ENCOUNTER]->(:Encounter)
        for c_node in condition_map.values():
            enc_ref = _normalize_reference_target(c_node.encounter, "Encounter")
            if enc_ref and enc_ref in encounter_map:
                _add_rel(
                    HasEncounterRelation(
                        start_node_id=c_node.id,
                        end_node_id=encounter_map[enc_ref].id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )

        # 4. (:BASED_ON) -> (:ServiceRequest)
        based_on_sources: list[FHIRDomainResourceNode] = [
            *imaging_study_map.values(),
            *diagnostic_report_map.values(),
            *procedure_map.values(),
            *observation_map.values(),
        ]
        for src in based_on_sources:
            for ref in getattr(src, "basedOn", None) or []:
                sr_ref = _normalize_reference_target(ref, "ServiceRequest")
                if sr_ref and sr_ref in service_request_map:
                    _add_rel(
                        BasedOnRelation(
                            start_node_id=src.id,
                            end_node_id=service_request_map[sr_ref].id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )

        # 5. (:DiagnosticReport)-[:BASED_ON_STUDY]->(:ImagingStudy)
        for dr_node in diagnostic_report_map.values():
            for ref in dr_node.imagingStudy or []:
                is_ref = _normalize_reference_target(ref, "ImagingStudy")
                if is_ref and is_ref in imaging_study_map:
                    _add_rel(
                        BasedOnStudyRelation(
                            start_node_id=dr_node.id,
                            end_node_id=imaging_study_map[is_ref].id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )

        # 6. (:Observation)-[:SUPPORTS_REPORT]->(:DiagnosticReport)
        for dr_node in diagnostic_report_map.values():
            for ref in dr_node.result or []:
                obs_ref = _normalize_reference_target(ref, "Observation")
                if obs_ref and obs_ref in observation_map:
                    _add_rel(
                        SupportsReportRelation(
                            start_node_id=observation_map[obs_ref].id,
                            end_node_id=dr_node.id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )

        # 7. (:Observation)-[:CONTAINS]->(:Observation) via hasMember
        for obs in resources.observations:
            obs_id = getattr(obs, "id", None)
            if not obs_id:
                continue
            parent_key = f"Observation/{obs_id}"
            parent_node = observation_map.get(parent_key)
            if not parent_node:
                continue
            raw_obs = obs.model_dump(mode="json", exclude_none=True)
            for member in raw_obs.get("hasMember") or []:
                member_ref = _normalize_reference_target(_extract_reference(member), "Observation")
                if member_ref and member_ref in observation_map:
                    _add_rel(
                        ContainsRelation(
                            start_node_id=parent_node.id,
                            end_node_id=observation_map[member_ref].id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )

        # 8. (:Encounter | :ImagingStudy | :Procedure)-[:PERFORMED_AT]->(:Location)
        for e_node in encounter_map.values():
            for ref in e_node.location or []:
                loc_target = _ensure_referenced_node(ref, {"Location"}, default_type="Location")
                if loc_target is not None:
                    _add_rel(
                        FhirPerformedAtRelation(
                            start_node_id=e_node.id,
                            end_node_id=loc_target.id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )
        for is_node in imaging_study_map.values():
            loc_target = _ensure_referenced_node(is_node.location, {"Location"}, default_type="Location")
            if loc_target is not None:
                _add_rel(
                    FhirPerformedAtRelation(
                        start_node_id=is_node.id,
                        end_node_id=loc_target.id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )
        for proc_node in procedure_map.values():
            loc_target = _ensure_referenced_node(proc_node.location, {"Location"}, default_type="Location")
            if loc_target is not None:
                _add_rel(
                    FhirPerformedAtRelation(
                        start_node_id=proc_node.id,
                        end_node_id=loc_target.id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )

        # 9. (:Encounter)-[:SERVICE_PROVIDER]->(:Organization)
        for e_node in encounter_map.values():
            org_target = _ensure_referenced_node(
                e_node.serviceProvider,
                {"Organization"},
                default_type="Organization",
            )
            if org_target is not None:
                _add_rel(
                    ServiceProviderRelation(
                        start_node_id=e_node.id,
                        end_node_id=org_target.id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )

        # 10. (:FHIR_Patient)-[:PART_OF]->(:Organization) via managingOrganization
        for p_node in patient_map.values():
            org_target = _ensure_referenced_node(
                p_node.managingOrganization,
                {"Organization"},
                default_type="Organization",
            )
            if org_target is not None:
                _add_rel(
                    PartOfRelation(
                        start_node_id=p_node.id,
                        end_node_id=org_target.id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )

        # 11. (:Practitioner | :Organization)-[:REQUESTS]->(:ServiceRequest) via requester
        for sr_node in service_request_map.values():
            req_target = _ensure_referenced_node(sr_node.requester, {"Practitioner", "Organization"})
            if req_target is not None:
                _add_rel(
                    RequestsRelation(
                        start_node_id=req_target.id,
                        end_node_id=sr_node.id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )

        # 12. (:Practitioner | :Organization)-[:CREATES]->(:DiagnosticReport) via performer
        for dr_node in diagnostic_report_map.values():
            for ref in dr_node.performer or []:
                perf_target = _ensure_referenced_node(ref, {"Practitioner", "Organization"})
                if perf_target is not None:
                    _add_rel(
                        CreatesRelation(
                            start_node_id=perf_target.id,
                            end_node_id=dr_node.id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )

        # 13. (:Practitioner | :Organization)-[:PERFORMS]->(:Encounter | :Observation | :Procedure)
        for e_node in encounter_map.values():
            for ref in e_node.participantIndividual or []:
                part_target = _ensure_referenced_node(ref, {"Practitioner", "Organization"})
                if part_target is not None:
                    _add_rel(
                        PerformsRelation(
                            start_node_id=part_target.id,
                            end_node_id=e_node.id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )
        for obs_node in observation_map.values():
            for ref in obs_node.performer or []:
                perf_target = _ensure_referenced_node(ref, {"Practitioner", "Organization"})
                if perf_target is not None:
                    _add_rel(
                        PerformsRelation(
                            start_node_id=perf_target.id,
                            end_node_id=obs_node.id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )
        for proc_node in procedure_map.values():
            for ref in proc_node.performer or []:
                perf_target = _ensure_referenced_node(ref, {"Practitioner", "Organization"})
                if perf_target is not None:
                    _add_rel(
                        PerformsRelation(
                            start_node_id=perf_target.id,
                            end_node_id=proc_node.id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )
            # Ensure nodes referenced as Procedure recorder / asserter are also generated
            _ensure_referenced_node(proc_node.recorder, {"Practitioner", "Organization"})
            _ensure_referenced_node(proc_node.asserter, {"Practitioner", "Organization"})

        # 14. (:Location | :Organization)-[:PART_OF]->(:Location | :Organization)
        for loc_node in list(location_map.values()):
            org_target = _ensure_referenced_node(
                loc_node.managingOrganization,
                {"Organization"},
                default_type="Organization",
            )
            if org_target is not None:
                _add_rel(
                    PartOfRelation(
                        start_node_id=loc_node.id,
                        end_node_id=org_target.id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )
            parent_loc = _ensure_referenced_node(loc_node.partOf, {"Location"}, default_type="Location")
            if parent_loc is not None:
                _add_rel(
                    PartOfRelation(
                        start_node_id=loc_node.id,
                        end_node_id=parent_loc.id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )
        for org_node in list(organization_map.values()):
            parent_org = _ensure_referenced_node(org_node.partOf, {"Organization"}, default_type="Organization")
            if parent_org is not None:
                _add_rel(
                    PartOfRelation(
                        start_node_id=org_node.id,
                        end_node_id=parent_org.id,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                )

        # 15. (:Practitioner)-[:BELONGS_TO]->(:Organization)
        for practitioner_node in list(practitioner_map.values()):
            for ref in practitioner_node.organization or []:
                org_target = _ensure_referenced_node(ref, {"Organization"}, default_type="Organization")
                if org_target is not None:
                    _add_rel(
                        FhirBelongsToRelation(
                            start_node_id=practitioner_node.id,
                            end_node_id=org_target.id,
                            test_id=test_id,
                            ActedBy=acted_by,
                        )
                    )

        return nodes, relations, stub_node_ids

    def convert_relevant_resources(
        self,
        resources: EncRelevantResources,
        test_id: Optional[str] = None,
        acted_by: str = "system",
    ) -> tuple[list[FHIRDomainResourceNode], list[AuditableRelation]]:
        """Convert EncRelevantResources into FHIRDomainResourceNode and Intra-FHIR AuditableRelation instances."""
        nodes, relations, _ = self._convert_relevant_resources_internal(
            resources=resources,
            test_id=test_id,
            acted_by=acted_by,
        )
        return nodes, relations

    @staticmethod
    def _serialize_node_props(node: FHIRDomainResourceNode) -> dict[str, Any]:
        """Serialize domain properties of a FHIRDomainResourceNode for CYPHER SET."""
        dumped = node.model_dump(by_alias=True, exclude_none=True)
        props: dict[str, Any] = {}
        for k, v in dumped.items():
            if k in _AUDIT_INTERNAL_FIELDS:
                continue
            if isinstance(v, datetime):
                props[k] = v.isoformat()
            elif isinstance(v, list) and v and any(isinstance(item, datetime) for item in v):
                props[k] = [item.isoformat() if isinstance(item, datetime) else item for item in v]
            else:
                props[k] = v
        return props

    async def _discover_cross_domain_relations(
        self,
        nodes: Sequence[FHIRDomainResourceNode],
        test_id: Optional[str] = None,
        acted_by: str = "system",
    ) -> list[AuditableRelation]:
        """Find existing DICOM nodes in Neo4j and build Cross-Domain FHIR<->DICOM relations."""
        cross_relations: list[AuditableRelation] = []
        seen_ids: set[str] = set()

        def _add(rel: AuditableRelation) -> None:
            if rel.id not in seen_ids:
                seen_ids.add(rel.id)
                cross_relations.append(rel)

        for node in nodes:
            if isinstance(node, FHIRPatientNode) and node.identifiers:
                records = await self.client.execute_query(
                    """
                    MATCH (p:Patient)
                    WHERE (p.Action IS NULL OR p.Action <> 'DELETE')
                      AND p.patient_id IS NOT NULL
                      AND ('|' + p.patient_id) IN $identifiers
                    RETURN p.id AS id
                    """,
                    {"identifiers": node.identifiers},
                )
                for rec in records:
                    if rec.get("id"):
                        _add(
                            SameAsRelation(
                                start_node_id=rec["id"],
                                end_node_id=node.id,
                                test_id=test_id,
                                ActedBy=acted_by,
                            )
                        )

            elif isinstance(node, ImagingStudyNode):
                if node.studyUid:
                    records = await self.client.execute_query(
                        """
                        MATCH (s:Study {study_instance_uid: $study_uid})
                        WHERE (s.Action IS NULL OR s.Action <> 'DELETE')
                        RETURN s.id AS id
                        """,
                        {"study_uid": node.studyUid},
                    )
                    for rec in records:
                        if rec.get("id"):
                            _add(
                                ReferencesStudyRelation(
                                    start_node_id=node.id,
                                    end_node_id=rec["id"],
                                    test_id=test_id,
                                    ActedBy=acted_by,
                                )
                            )

                if node.seriesUid:
                    records = await self.client.execute_query(
                        """
                        MATCH (se:Series)
                        WHERE se.series_instance_uid IN $series_uids
                          AND (se.Action IS NULL OR se.Action <> 'DELETE')
                        RETURN se.id AS id
                        """,
                        {"series_uids": node.seriesUid},
                    )
                    for rec in records:
                        if rec.get("id"):
                            _add(
                                ReferencesSeriesRelation(
                                    start_node_id=node.id,
                                    end_node_id=rec["id"],
                                    test_id=test_id,
                                    ActedBy=acted_by,
                                )
                            )

                if node.instanceUid:
                    records = await self.client.execute_query(
                        """
                        MATCH (i:Instance)
                        WHERE i.sop_instance_uid IN $instance_uids
                          AND (i.Action IS NULL OR i.Action <> 'DELETE')
                        RETURN i.id AS id
                        """,
                        {"instance_uids": node.instanceUid},
                    )
                    for rec in records:
                        if rec.get("id"):
                            _add(
                                ReferencesInstanceRelation(
                                    start_node_id=node.id,
                                    end_node_id=rec["id"],
                                    test_id=test_id,
                                    ActedBy=acted_by,
                                )
                            )

            elif isinstance(node, ServiceRequestNode) and node.identifiers:
                records = await self.client.execute_query(
                    """
                    MATCH (s:Study)
                    WHERE (s.Action IS NULL OR s.Action <> 'DELETE')
                      AND s.accession_number IS NOT NULL
                      AND trim(s.accession_number) <> ''
                      AND ('|' + trim(s.accession_number)) IN $identifiers
                    RETURN s.id AS id
                    """,
                    {"identifiers": node.identifiers},
                )
                for rec in records:
                    if rec.get("id"):
                        _add(
                            FulfilledByRelation(
                                start_node_id=node.id,
                                end_node_id=rec["id"],
                                test_id=test_id,
                                ActedBy=acted_by,
                            )
                        )

        return cross_relations

    async def upsert_relevant_resources(
        self,
        resources: EncRelevantResources,
        test_id: Optional[str] = None,
        acted_by: str = "system",
    ) -> dict[str, Any]:
        """Safely upsert all FHIR resources and relationships from EncRelevantResources into Neo4j."""
        await self.graph_service.init_schema_constraints()

        nodes, intra_relations, stub_node_ids = self._convert_relevant_resources_internal(
            resources=resources,
            test_id=test_id,
            acted_by=acted_by,
        )

        upserted_nodes: list[dict[str, Any]] = []
        persisted_id_map: dict[str, str] = {}
        for node in nodes:
            label = node.__label__
            props = self._serialize_node_props(node)
            expires_at = node.ExpiresAt.isoformat() if node.ExpiresAt else None
            op_token = uuid.uuid4().hex
            meta_version_id, meta_last_updated = _extract_fhir_meta(node.resource)
            if node.id in stub_node_ids:
                query = f"""
                MERGE (n:{label} {{uid: $uid}})
                ON CREATE SET n.id = $id,
                              n += $props,
                              n._is_stub = true,
                              n.Action = "CREATE",
                              n.ActedAt = datetime({{timezone: 'UTC'}}),
                              n.ActedBy = $acted_by,
                              n.CreatedAt = datetime({{timezone: 'UTC'}}),
                              n.ExpiresAt = CASE WHEN $expires_at IS NOT NULL THEN datetime($expires_at) ELSE null END,
                              n._op_token = $op_token
                WITH n, (coalesce(n._op_token, '') = $op_token) AS was_created
                FOREACH (_ IN CASE WHEN was_created THEN [1] ELSE [] END |
                    REMOVE n._op_token
                )
                WITH n, was_created,
                     (NOT was_created AND coalesce(n._is_stub, false) = true
                      AND n.name IS NULL AND $stub_name IS NOT NULL) AS should_update
                FOREACH (_ IN CASE WHEN should_update THEN [1] ELSE [] END |
                    SET n.name = $stub_name,
                        n.resource = coalesce($resource, n.resource),
                        n.test_id = coalesce($test_id, n.test_id),
                        n.Action = "UPDATE",
                        n.ActedAt = datetime({{timezone: 'UTC'}}),
                        n.ActedBy = $acted_by,
                        n.UpdatedAt = datetime({{timezone: 'UTC'}}),
                        n.ExpiresAt = CASE WHEN $expires_at IS NOT NULL
                                           THEN datetime($expires_at)
                                           ELSE n.ExpiresAt END
                )
                RETURN n.id AS id,
                       n.uid AS uid,
                       n.resource_id AS resource_id,
                       CASE WHEN was_created THEN "CREATE"
                            WHEN should_update THEN "UPDATE"
                            ELSE "UNCHANGED" END AS action
                """
                params: dict[str, Any] = {
                    "id": node.id,
                    "uid": node.uid,
                    "props": props,
                    "stub_name": props.get("name"),
                    "resource": node.resource,
                    "test_id": node.test_id,
                    "acted_by": acted_by,
                    "expires_at": expires_at,
                    "op_token": op_token,
                }
            else:
                query = f"""
                MERGE (n:{label} {{uid: $uid}})
                ON CREATE SET n.id = $id,
                              n += $props,
                              n.metaVersionId = $meta_version_id,
                              n.metaLastUpdated = $meta_last_updated,
                              n._is_stub = false,
                              n.Action = "CREATE",
                              n.ActedAt = datetime({{timezone: 'UTC'}}),
                              n.ActedBy = $acted_by,
                              n.CreatedAt = datetime({{timezone: 'UTC'}}),
                              n.ExpiresAt = CASE WHEN $expires_at IS NOT NULL THEN datetime($expires_at) ELSE null END,
                              n._op_token = $op_token
                WITH n, (coalesce(n._op_token, '') = $op_token) AS was_created
                FOREACH (_ IN CASE WHEN was_created THEN [1] ELSE [] END |
                    REMOVE n._op_token
                )
                WITH n, was_created,
                     (NOT was_created AND (
                         coalesce(n._is_stub, false) = true
                         OR ($status IS NOT NULL AND (n.status IS NULL OR n.status <> $status))
                         OR ($meta_version_id IS NOT NULL AND coalesce(n.metaVersionId, '') <> $meta_version_id)
                         OR ($meta_last_updated IS NOT NULL AND coalesce(n.metaLastUpdated, '') <> $meta_last_updated)
                         OR ($resource IS NOT NULL AND coalesce(n.resource, '') <> $resource)
                         OR ($resource_uri IS NOT NULL AND coalesce(n.resourceUri, '') <> $resource_uri)
                     )) AS should_update
                FOREACH (_ IN CASE WHEN should_update THEN [1] ELSE [] END |
                    SET n += $props,
                        n.metaVersionId = coalesce($meta_version_id, n.metaVersionId),
                        n.metaLastUpdated = coalesce($meta_last_updated, n.metaLastUpdated),
                        n._is_stub = false,
                        n.Action = "UPDATE",
                        n.ActedAt = datetime({{timezone: 'UTC'}}),
                        n.ActedBy = $acted_by,
                        n.UpdatedAt = datetime({{timezone: 'UTC'}}),
                        n.ExpiresAt = CASE WHEN $expires_at IS NOT NULL
                                           THEN datetime($expires_at)
                                           ELSE n.ExpiresAt END
                )
                RETURN n.id AS id,
                       n.uid AS uid,
                       n.resource_id AS resource_id,
                       CASE WHEN was_created THEN "CREATE"
                            WHEN should_update THEN "UPDATE"
                            ELSE "UNCHANGED" END AS action
                """
                params = {
                    "id": node.id,
                    "uid": node.uid,
                    "props": props,
                    "status": node.status,
                    "meta_version_id": meta_version_id,
                    "meta_last_updated": meta_last_updated,
                    "resource": node.resource,
                    "resource_uri": node.resourceUri,
                    "acted_by": acted_by,
                    "expires_at": expires_at,
                    "op_token": op_token,
                }
            records = await self.client.execute_query(query, params)
            rec = (
                records[0]
                if records
                else {
                    "id": node.id,
                    "uid": node.uid,
                    "resource_id": node.resource_id,
                    "action": "CREATE",
                }
            )
            persisted_id_map[node.id] = rec["id"]
            node_info = {
                "id": rec["id"],
                "label": label,
                "uid": rec["uid"],
                "resource_id": rec["resource_id"],
                "action": rec["action"],
            }
            upserted_nodes.append(node_info)
            logger.info(
                "fhir_node_upserted",
                node_id=node_info["id"],
                label=node_info["label"],
                uid=node_info["uid"],
                resource_id=node_info["resource_id"],
                action=node_info["action"],
            )

        cross_relations = await self._discover_cross_domain_relations(
            nodes=nodes,
            test_id=test_id,
            acted_by=acted_by,
        )
        all_relations = [*intra_relations, *cross_relations]

        upserted_relations: list[dict[str, Any]] = []
        for rel in all_relations:
            rel_type = rel.__type__
            expires_at = rel.ExpiresAt.isoformat() if rel.ExpiresAt else None
            start_node_id = persisted_id_map.get(rel.start_node_id, rel.start_node_id)
            end_node_id = persisted_id_map.get(rel.end_node_id, rel.end_node_id)
            if start_node_id != rel.start_node_id or end_node_id != rel.end_node_id:
                rel_id = generate_deterministic_id(
                    {
                        "start_node_id": start_node_id,
                        "type": rel_type,
                        "end_node_id": end_node_id,
                    }
                )
            else:
                rel_id = rel.id
            op_token = uuid.uuid4().hex
            rel_query = f"""
            MATCH (a {{id: $start_node_id}})
            MATCH (b {{id: $end_node_id}})
            MERGE (a)-[r:{rel_type} {{id: $id}}]->(b)
            ON CREATE SET r.test_id = $test_id,
                          r.Action = "CREATE",
                          r.ActedAt = datetime({{timezone: 'UTC'}}),
                          r.ActedBy = $acted_by,
                          r.CreatedAt = datetime({{timezone: 'UTC'}}),
                          r.ExpiresAt = CASE WHEN $expires_at IS NOT NULL THEN datetime($expires_at) ELSE null END,
                          r._op_token = $op_token
            WITH a, b, r, (coalesce(r._op_token, '') = $op_token) AS was_created
            FOREACH (_ IN CASE WHEN was_created THEN [1] ELSE [] END |
                REMOVE r._op_token
            )
            RETURN r.id AS id,
                   type(r) AS type,
                   a.id AS start_node_id,
                   b.id AS end_node_id,
                   CASE WHEN was_created THEN "CREATE" ELSE "UNCHANGED" END AS action
            """
            records = await self.client.execute_query(
                rel_query,
                {
                    "id": rel_id,
                    "start_node_id": start_node_id,
                    "end_node_id": end_node_id,
                    "test_id": rel.test_id,
                    "acted_by": acted_by,
                    "expires_at": expires_at,
                    "op_token": op_token,
                },
            )
            rec = (
                records[0]
                if records
                else {
                    "id": rel_id,
                    "type": rel_type,
                    "start_node_id": start_node_id,
                    "end_node_id": end_node_id,
                    "action": "CREATE",
                }
            )
            rel_info = {
                "id": rec["id"],
                "type": rec["type"],
                "start_node_id": rec["start_node_id"],
                "end_node_id": rec["end_node_id"],
                "action": rec["action"],
            }
            upserted_relations.append(rel_info)
            logger.info(
                "fhir_relation_upserted",
                relation_id=rel_info["id"],
                type=rel_info["type"],
                start_node_id=rel_info["start_node_id"],
                end_node_id=rel_info["end_node_id"],
                action=rel_info["action"],
            )

        has_changes = any(n.get("action") != "UNCHANGED" for n in upserted_nodes) or any(
            r.get("action") != "UNCHANGED" for r in upserted_relations
        )
        if has_changes:
            self.invalidate_encounter_cache()

        return {
            "nodes": upserted_nodes,
            "relationships": upserted_relations,
            "node_ids": [n["id"] for n in upserted_nodes],
            "relationship_ids": [r["id"] for r in upserted_relations],
        }

    async def link_encounter_to_group(
        self,
        encounter_id: str,
        group_id: str,
        test_id: Optional[str] = None,
        acted_by: str = "fhir_actor",
    ) -> dict[str, Any]:
        """Create an idempotent (:Encounter)-[:BELONGS_TO]->(:Group) relationship in Neo4j.

        Returns a structured status dictionary distinguishing:
        - ``LINKED``: Active Encounter and active non-deleted Group matched and linked.
        - ``GROUP_NOT_FOUND``: No ``:Group`` node exists with ``id == group_id``.
        - ``GROUP_INACTIVE_OR_DELETED``: ``:Group`` node exists but is soft-deleted
          (``Action == 'DELETE'``) or inactive (``is_active == False``).
        - ``ENCOUNTER_NOT_FOUND``: Target ``:Encounter`` node was not found or Group
          became unavailable before merge.
        """
        group_records = await self.client.execute_query(
            """
            MATCH (g:Group {id: $group_id})
            RETURN g.id AS id,
                   g.Action AS action,
                   coalesce(g.is_active, true) AS is_active
            LIMIT 1
            """,
            {"group_id": group_id},
        )
        if not group_records:
            return {
                "linked": False,
                "status": "GROUP_NOT_FOUND",
                "group_id": group_id,
                "encounter_id": encounter_id,
                "reason": "Group node does not exist",
            }

        grp = group_records[0]
        group_action = grp.get("action")
        group_is_active = grp.get("is_active")
        if group_action == "DELETE" or group_is_active is False:
            return {
                "linked": False,
                "status": "GROUP_INACTIVE_OR_DELETED",
                "group_id": group_id,
                "encounter_id": encounter_id,
                "group_action": group_action,
                "group_is_active": group_is_active,
                "reason": "Group node is soft-deleted or inactive",
            }

        rel = BelongsToRelation(
            start_node_id=encounter_id,
            end_node_id=group_id,
            test_id=test_id,
            ActedBy=acted_by,
        )
        expires_at = rel.ExpiresAt.isoformat() if rel.ExpiresAt else None
        op_token = uuid.uuid4().hex
        rel_query = """
        MATCH (e:Encounter {id: $encounter_id})
        WHERE (e.Action IS NULL OR e.Action <> 'DELETE')
        MATCH (g:Group {id: $group_id})
        WHERE (g.Action IS NULL OR g.Action <> 'DELETE')
          AND coalesce(g.is_active, true) = true
        MERGE (e)-[r:BELONGS_TO {id: $id}]->(g)
        ON CREATE SET r.test_id = $test_id,
                      r.Action = "CREATE",
                      r.ActedAt = datetime({timezone: 'UTC'}),
                      r.ActedBy = $acted_by,
                      r.CreatedAt = datetime({timezone: 'UTC'}),
                      r.ExpiresAt = CASE WHEN $expires_at IS NOT NULL THEN datetime($expires_at) ELSE null END,
                      r._op_token = $op_token
        WITH e, g, r, (coalesce(r._op_token, '') = $op_token) AS was_created
        FOREACH (_ IN CASE WHEN was_created THEN [1] ELSE [] END |
            REMOVE r._op_token
        )
        RETURN r.id AS id,
               type(r) AS type,
               e.id AS start_node_id,
               g.id AS end_node_id,
               CASE WHEN was_created THEN "CREATE" ELSE "UNCHANGED" END AS action
        """
        records = await self.client.execute_query(
            rel_query,
            {
                "id": rel.id,
                "encounter_id": encounter_id,
                "group_id": group_id,
                "test_id": rel.test_id,
                "acted_by": acted_by,
                "expires_at": expires_at,
                "op_token": op_token,
            },
        )
        if not records:
            return {
                "linked": False,
                "status": "ENCOUNTER_NOT_FOUND",
                "group_id": group_id,
                "encounter_id": encounter_id,
                "reason": "Encounter node not found or Group became unavailable",
            }

        rec = records[0]
        rel_info = {
            "id": rec["id"],
            "type": rec["type"],
            "start_node_id": rec["start_node_id"],
            "end_node_id": rec["end_node_id"],
            "action": rec["action"],
        }
        logger.info(
            "fhir_relation_upserted",
            relation_id=rel_info["id"],
            type=rel_info["type"],
            start_node_id=rel_info["start_node_id"],
            end_node_id=rel_info["end_node_id"],
            action=rel_info["action"],
        )
        self.invalidate_encounter_cache([encounter_id])
        return {
            "linked": True,
            "status": "LINKED",
            "group_id": group_id,
            "encounter_id": encounter_id,
            "relationship": rel_info,
        }

    async def cleanup_upserted_resources(
        self,
        test_id: Optional[str] = None,
        node_ids: Optional[Sequence[str]] = None,
        relationship_ids: Optional[Sequence[str]] = None,
    ) -> dict[str, int]:
        """Clean up FHIR nodes and relationships created during testing or ingestion."""
        deleted_rels = 0
        deleted_nodes = 0

        if relationship_ids:
            rel_res = await self.client.execute_query(
                """
                MATCH ()-[r]->()
                WHERE r.id IN $rel_ids
                DELETE r
                RETURN count(r) AS deleted_count
                """,
                {"rel_ids": list(relationship_ids)},
            )
            deleted_rels += int(rel_res[0].get("deleted_count", 0)) if rel_res else 0

        if test_id:
            rel_test_res = await self.client.execute_query(
                """
                MATCH ()-[r {test_id: $test_id}]->()
                DELETE r
                RETURN count(r) AS deleted_count
                """,
                {"test_id": test_id},
            )
            deleted_rels += int(rel_test_res[0].get("deleted_count", 0)) if rel_test_res else 0

        if node_ids:
            node_res = await self.client.execute_query(
                """
                MATCH (n)
                WHERE n.id IN $node_ids
                DETACH DELETE n
                RETURN count(n) AS deleted_count
                """,
                {"node_ids": list(node_ids)},
            )
            deleted_nodes += int(node_res[0].get("deleted_count", 0)) if node_res else 0

        if test_id:
            node_test_res = await self.client.execute_query(
                """
                MATCH (n {test_id: $test_id})
                DETACH DELETE n
                RETURN count(n) AS deleted_count
                """,
                {"test_id": test_id},
            )
            deleted_nodes += int(node_test_res[0].get("deleted_count", 0)) if node_test_res else 0

        logger.info(
            "fhir_resources_cleaned_up",
            test_id=test_id,
            deleted_nodes=deleted_nodes,
            deleted_relationships=deleted_rels,
        )
        return {
            "deleted_nodes": deleted_nodes,
            "deleted_relationships": deleted_rels,
        }

    def invalidate_encounter_cache(self, encounter_ids: Optional[Sequence[str]] = None) -> None:
        """Invalidate cached Encounter clinical context entries (all entries if encounter_ids is None)."""
        invalidate_encounter_context_cache(encounter_ids)

    async def get_encounter_clinical_context(
        self,
        encounter_id: str,
        *,
        resource_types: Optional[Sequence[str]] = None,
        accessible_group_ids: Optional[list[str]] = None,
        include_tests: bool = False,
        test_id: Optional[str] = None,
        bypass_cache: bool = False,
        actor_id: str = "service:fhir",
        actor: str = "api",
    ) -> Optional[EncounterClinicalContext]:
        """Return aggregated, cached clinical context for a Neo4j Encounter node id.

        Direct Encounter relationships only (Condition via :HAS_ENCOUNTER; Observation,
        Procedure, ImagingStudy, ServiceRequest, DiagnosticReport via :PERFORMED_IN),
        plus linked FHIR_Patient, Location, Organization, and Practitioner nodes.

        Both cache misses and cache hits (authorized ``200`` and denied ``403``) emit
        ``AuditAction.FHIR_ENCOUNTER_CONTEXT_ACCESSED`` with ``cache_hit`` recorded in
        ``details``. Info logs are emitted on cache misses only to avoid log spam.
        """
        clean_enc_id = (encounter_id or "").strip()
        if not clean_enc_id:
            raise ValueError("encounter_id must be a non-empty Neo4j Encounter node id")

        selected_types = _normalize_context_resource_types(resource_types)
        clean_test_id = test_id.strip() if isinstance(test_id, str) and test_id.strip() else None
        cache_key = (clean_enc_id, bool(include_tests), clean_test_id or "")

        settings = get_settings()
        ttl_sec = max(int(getattr(settings, "FHIR_CONTEXT_CACHE_TTL_SEC", 300)), 0)
        max_size = max(int(getattr(settings, "FHIR_CONTEXT_CACHE_MAX_SIZE", 256)), 1)

        if not bypass_cache and ttl_sec > 0:
            cached = _ENCOUNTER_CONTEXT_CACHE.get(cache_key, ttl_sec=ttl_sec)
            if cached is not None:
                if not _is_encounter_accessible(
                    cached.owning_group_ids,
                    cached.fallback_group_ids,
                    accessible_group_ids,
                ):
                    record_audit(
                        action=AuditAction.FHIR_ENCOUNTER_CONTEXT_ACCESSED,
                        actor_id=actor_id,
                        actor=actor,
                        target_id=f"encounter:{clean_enc_id}",
                        target=f"Encounter {clean_enc_id}",
                        status_code=403,
                        status_message="Forbidden",
                        severity="WARNING",
                        result="Encounter not accessible in caller group scope",
                        details={"encounter_id": clean_enc_id, "cache_hit": True, "authorized": False},
                        test_id=clean_test_id,
                    )
                    return None
                hit_ctx = cached.context.model_copy(
                    update={"cache_hit": True, "cached_at": cached.cached_at_iso},
                    deep=True,
                )
                record_audit(
                    action=AuditAction.FHIR_ENCOUNTER_CONTEXT_ACCESSED,
                    actor_id=actor_id,
                    actor=actor,
                    target_id=f"encounter:{clean_enc_id}",
                    target=hit_ctx.encounter.fhir_ref,
                    status_code=200,
                    status_message="OK",
                    severity="INFO",
                    result="Encounter clinical context retrieved from cache",
                    details={
                        "encounter_id": clean_enc_id,
                        "fhir_ref": hit_ctx.encounter.fhir_ref,
                        "cache_hit": True,
                        "counts": hit_ctx.counts,
                        "resource_types": sorted(t.value for t in selected_types) if selected_types else None,
                    },
                    test_id=clean_test_id,
                )
                return _slice_encounter_context(hit_ctx, selected_types)

        records = await self.client.execute_query(
            _build_encounter_context_cypher(),
            {
                "encounter_id": clean_enc_id,
                "include_tests": bool(include_tests),
                "test_id": clean_test_id,
            },
        )
        if not records:
            record_audit(
                action=AuditAction.FHIR_ENCOUNTER_CONTEXT_ACCESSED,
                actor_id=actor_id,
                actor=actor,
                target_id=f"encounter:{clean_enc_id}",
                target=f"Encounter {clean_enc_id}",
                status_code=404,
                status_message="Not Found",
                severity="WARNING",
                result="Encounter not found",
                details={"encounter_id": clean_enc_id, "cache_hit": False, "found": False},
                test_id=clean_test_id,
            )
            return None

        row = records[0]
        enc_props = row.get("encounter_props") or {}
        if not enc_props:
            return None

        owning_group_ids = frozenset(str(g) for g in (row.get("owning_group_ids") or []) if g)
        fallback_group_ids = frozenset(str(g) for g in (row.get("fallback_group_ids") or []) if g)

        cached_at_iso = datetime.now(timezone.utc).isoformat()
        full_ctx = _assemble_encounter_clinical_context(row, cache_hit=False, cached_at=cached_at_iso)

        if ttl_sec > 0:
            _ENCOUNTER_CONTEXT_CACHE.set(
                cache_key,
                _EncounterCacheEntry(
                    context=full_ctx,
                    owning_group_ids=owning_group_ids,
                    fallback_group_ids=fallback_group_ids,
                    created_at_mono=time.monotonic(),
                    cached_at_iso=cached_at_iso,
                ),
                max_size=max_size,
            )

        if not _is_encounter_accessible(owning_group_ids, fallback_group_ids, accessible_group_ids):
            record_audit(
                action=AuditAction.FHIR_ENCOUNTER_CONTEXT_ACCESSED,
                actor_id=actor_id,
                actor=actor,
                target_id=f"encounter:{clean_enc_id}",
                target=f"Encounter {clean_enc_id}",
                status_code=403,
                status_message="Forbidden",
                severity="WARNING",
                result="Encounter not accessible in caller group scope",
                details={"encounter_id": clean_enc_id, "cache_hit": False, "authorized": False},
                test_id=clean_test_id,
            )
            return None

        logger.info(
            "fhir_encounter_context_loaded",
            encounter_id=clean_enc_id,
            cache_hit=False,
            counts=full_ctx.counts,
        )
        record_audit(
            action=AuditAction.FHIR_ENCOUNTER_CONTEXT_ACCESSED,
            actor_id=actor_id,
            actor=actor,
            target_id=f"encounter:{clean_enc_id}",
            target=full_ctx.encounter.fhir_ref,
            status_code=200,
            status_message="OK",
            severity="INFO",
            result="Encounter clinical context retrieved from Neo4j",
            details={
                "encounter_id": clean_enc_id,
                "fhir_ref": full_ctx.encounter.fhir_ref,
                "cache_hit": False,
                "counts": full_ctx.counts,
                "resource_types": sorted(t.value for t in selected_types) if selected_types else None,
            },
            test_id=clean_test_id,
        )
        return _slice_encounter_context(full_ctx.model_copy(deep=True), selected_types)

    async def locate_service_requests(
        self,
        *,
        study_instance_uid: Optional[str] = None,
        accession_number: Optional[str] = None,
        series_instance_uid: Optional[str] = None,
        sop_instance_uid: Optional[str] = None,
        patient_id: Optional[str] = None,
        include_context: bool = False,
        resource_types: Optional[Sequence[str]] = None,
        accessible_group_ids: Optional[list[str]] = None,
        include_tests: bool = False,
        test_id: Optional[str] = None,
        bypass_cache: bool = False,
        actor_id: str = "service:fhir",
        actor: str = "api",
    ) -> ServiceRequestLocatorResult:
        """Locate ServiceRequest (ImagingOrder) and ImagingStudy nodes encapsulated under Encounter(s).

        Raises ``ServiceRequestNotFoundError`` when neither a ServiceRequest nor an ImagingStudy
        can be located (or when all matches fall outside the caller's accessible groups).
        """
        clean_study_uid = study_instance_uid.strip() if isinstance(study_instance_uid, str) else ""
        clean_acc = accession_number.strip() if isinstance(accession_number, str) else ""
        clean_series_uid = series_instance_uid.strip() if isinstance(series_instance_uid, str) else ""
        clean_sop_uid = sop_instance_uid.strip() if isinstance(sop_instance_uid, str) else ""
        clean_patient_id = patient_id.strip() if isinstance(patient_id, str) else ""
        clean_test_id = test_id.strip() if isinstance(test_id, str) and test_id.strip() else None

        if not any((clean_study_uid, clean_acc, clean_series_uid, clean_sop_uid, clean_patient_id)):
            raise ValueError(
                "At least one of study_instance_uid, accession_number, series_instance_uid, "
                "sop_instance_uid, or patient_id must be provided."
            )

        selected_types = _normalize_context_resource_types(resource_types)

        query_map: dict[str, Optional[str]] = {
            "study_instance_uid": clean_study_uid or None,
            "accession_number": clean_acc or None,
            "series_instance_uid": clean_series_uid or None,
            "sop_instance_uid": clean_sop_uid or None,
            "patient_id": clean_patient_id or None,
        }

        records = await self.client.execute_query(
            _build_locate_service_requests_cypher(),
            {
                "study_instance_uid": clean_study_uid or None,
                "accession_number": clean_acc or None,
                "series_instance_uid": clean_series_uid or None,
                "sop_instance_uid": clean_sop_uid or None,
                "patient_id": clean_patient_id or None,
                "include_tests": bool(include_tests),
                "test_id": clean_test_id,
            },
        )
        row = records[0] if records else {}
        matched_studies_raw = row.get("matched_studies") or []
        matched_patients_raw = row.get("matched_patients") or []
        accessible_patient_exists = False
        for pat in matched_patients_raw:
            if not isinstance(pat, Mapping):
                continue
            pat_groups = frozenset(str(g) for g in (pat.get("group_ids") or []) if g)
            if _is_encounter_accessible(pat_groups, frozenset(), accessible_group_ids):
                accessible_patient_exists = True
                break
        matched_dicom_patient_exists = bool(
            accessible_patient_exists
            or (accessible_group_ids is None and row.get("matched_dicom_patient_exists", False))
        )
        sr_hits = row.get("sr_hits") or []
        is_hits = row.get("is_hits") or []

        matched_studies: list[MatchedStudyRef] = []
        seen_study_ids: set[str] = set()
        for st in matched_studies_raw:
            if not isinstance(st, Mapping) or not st.get("id"):
                continue
            sid = str(st["id"])
            if sid in seen_study_ids:
                continue
            st_study_groups = frozenset(str(g) for g in (st.get("study_group_ids") or []) if g)
            st_patient_groups = frozenset(str(g) for g in (st.get("patient_group_ids") or []) if g)
            if not _is_encounter_accessible(st_study_groups, st_patient_groups, accessible_group_ids):
                continue
            seen_study_ids.add(sid)
            matched_studies.append(
                MatchedStudyRef(
                    id=sid,
                    study_instance_uid=str(st.get("study_instance_uid") or ""),
                    accession_number=str(st["accession_number"]).strip()
                    if st.get("accession_number") is not None
                    else None,
                    study_date=_to_iso_string(st.get("study_date")),
                    study_description=str(st["study_description"]) if st.get("study_description") is not None else None,
                )
            )

        enc_buckets: dict[str, dict[str, Any]] = {}
        unlinked_srs: dict[str, ServiceRequestSummary] = {}
        unlinked_iss: dict[str, ImagingStudySummary] = {}

        def _ensure_enc_bucket(enc_props: Mapping[str, Any]) -> dict[str, Any]:
            enc_summary = _build_encounter_summary(enc_props)
            bucket = enc_buckets.get(enc_summary.id)
            if bucket is None:
                bucket = {
                    "encounter": enc_summary,
                    "service_requests": {},
                    "imaging_studies": {},
                    "link_paths": set(),
                }
                enc_buckets[enc_summary.id] = bucket
            return bucket

        def _hit_accessible(hit: Mapping[str, Any], has_encounter: bool) -> bool:
            if has_encounter:
                owning = frozenset(str(g) for g in (hit.get("enc_owning_group_ids") or []) if g)
                fallback = frozenset(str(g) for g in (hit.get("enc_fallback_group_ids") or []) if g)
                return _is_encounter_accessible(owning, fallback, accessible_group_ids)
            study_groups = frozenset(str(g) for g in (hit.get("study_group_ids") or []) if g)
            patient_groups = frozenset(str(g) for g in (hit.get("patient_group_ids") or []) if g)
            return _is_encounter_accessible(study_groups, patient_groups, accessible_group_ids)

        for hit in sr_hits:
            if not isinstance(hit, Mapping):
                continue
            props = hit.get("props")
            if not isinstance(props, Mapping) or not props.get("id"):
                continue
            enc_props = hit.get("enc_props")
            has_enc = isinstance(enc_props, Mapping) and bool(enc_props.get("id"))
            if not _hit_accessible(hit, has_enc):
                continue
            sr_summary = _build_service_request_summary(props)
            link_path = str(hit.get("link_path") or "").strip()
            if has_enc:
                bucket = _ensure_enc_bucket(enc_props)
                bucket["service_requests"][sr_summary.id] = sr_summary
                if link_path:
                    bucket["link_paths"].add(link_path)
            else:
                unlinked_srs[sr_summary.id] = sr_summary

        for hit in is_hits:
            if not isinstance(hit, Mapping):
                continue
            props = hit.get("props")
            if not isinstance(props, Mapping) or not props.get("id"):
                continue
            enc_props = hit.get("enc_props")
            has_enc = isinstance(enc_props, Mapping) and bool(enc_props.get("id"))
            if not _hit_accessible(hit, has_enc):
                continue
            is_summary = _build_imaging_study_summary(props)
            link_path = str(hit.get("link_path") or "").strip()
            if has_enc:
                bucket = _ensure_enc_bucket(enc_props)
                bucket["imaging_studies"][is_summary.id] = is_summary
                if link_path:
                    bucket["link_paths"].add(link_path)
            else:
                unlinked_iss[is_summary.id] = is_summary

        total_srs = sum(len(b["service_requests"]) for b in enc_buckets.values()) + len(unlinked_srs)
        total_iss = sum(len(b["imaging_studies"]) for b in enc_buckets.values()) + len(unlinked_iss)

        desc_parts = [f"{k}={v}" for k, v in query_map.items() if v]
        query_desc = ", ".join(desc_parts)

        if total_srs == 0 and total_iss == 0:
            dicom_exists = bool(matched_studies) or matched_dicom_patient_exists
            if dicom_exists:
                msg = (
                    f"No linked FHIR ServiceRequest or ImagingStudy found for ({query_desc}). "
                    "The DICOM record exists in Neo4j; please initiate a FHIR ingestion request "
                    "for the ServiceRequest or ImagingStudy."
                )
            else:
                msg = (
                    f"No DICOM study/patient or linked FHIR ServiceRequest/ImagingStudy found for ({query_desc}). "
                    "Verify the identifier and ensure DICOM and FHIR ingestion have completed "
                    "(initiate a FHIR ingestion request for the ServiceRequest or ImagingStudy if missing)."
                )
            record_audit(
                action=AuditAction.FHIR_SERVICE_REQUEST_LOCATED,
                actor_id=actor_id,
                actor=actor,
                target_id=f"service_request_lookup:{clean_study_uid or clean_acc or clean_patient_id or clean_sop_uid}",
                target=query_desc,
                status_code=404,
                status_message="Not Found",
                severity="WARNING",
                result=msg,
                details={"query": query_map, "dicom_exists": dicom_exists, "found": False},
                test_id=clean_test_id,
            )
            raise ServiceRequestNotFoundError(msg)

        warnings: list[str] = []
        if total_srs > 0 and total_iss == 0:
            warnings.append(
                f"No linked ImagingStudy found for ({query_desc}); "
                "consider initiating a FHIR ingestion request for ImagingStudy."
            )
        if total_iss > 0 and total_srs == 0:
            warnings.append(
                f"No linked ServiceRequest found for ({query_desc}); "
                "consider initiating a FHIR ingestion request for ServiceRequest."
            )

        encounter_groups: list[EncounterOrderGroup] = []
        for enc_id in sorted(enc_buckets.keys()):
            bucket = enc_buckets[enc_id]
            srs_sorted = sorted(bucket["service_requests"].values(), key=lambda x: x.id)
            iss_sorted = sorted(bucket["imaging_studies"].values(), key=lambda x: x.id)
            ctx: Optional[EncounterClinicalContext] = None
            if include_context:
                ctx = await self.get_encounter_clinical_context(
                    enc_id,
                    resource_types=[t.value for t in selected_types] if selected_types else None,
                    accessible_group_ids=accessible_group_ids,
                    include_tests=include_tests,
                    test_id=clean_test_id,
                    bypass_cache=bypass_cache,
                    actor_id=actor_id,
                    actor=actor,
                )
            encounter_groups.append(
                EncounterOrderGroup(
                    encounter=bucket["encounter"],
                    service_requests=srs_sorted,
                    imaging_studies=iss_sorted,
                    link_paths=sorted(bucket["link_paths"]),
                    clinical_context=ctx,
                )
            )

        result = ServiceRequestLocatorResult(
            query=query_map,
            matched_studies=matched_studies,
            encounters=encounter_groups,
            unlinked_service_requests=sorted(unlinked_srs.values(), key=lambda x: x.id),
            unlinked_imaging_studies=sorted(unlinked_iss.values(), key=lambda x: x.id),
            warnings=warnings,
        )
        record_audit(
            action=AuditAction.FHIR_SERVICE_REQUEST_LOCATED,
            actor_id=actor_id,
            actor=actor,
            target_id=f"service_request_lookup:{clean_study_uid or clean_acc or clean_patient_id or clean_sop_uid}",
            target=query_desc,
            status_code=200,
            status_message="OK",
            severity="INFO",
            result=(
                f"Located {total_srs} ServiceRequest(s) and {total_iss} ImagingStudy(ies) "
                f"across {len(encounter_groups)} Encounter(s)"
            ),
            details={
                "query": query_map,
                "encounter_count": len(encounter_groups),
                "service_request_count": total_srs,
                "imaging_study_count": total_iss,
                "warnings": warnings,
                "include_context": include_context,
            },
            test_id=clean_test_id,
        )
        return result


# =============================================================================
# Encounter Clinical Context Cache, Read-Time Projection & Cypher Builders
# =============================================================================


class ServiceRequestNotFoundError(LookupError):
    """Raised when no linked ServiceRequest or ImagingStudy can be located."""


@dataclass
class _EncounterCacheEntry:
    context: EncounterClinicalContext
    owning_group_ids: frozenset[str]
    fallback_group_ids: frozenset[str]
    created_at_mono: float
    cached_at_iso: str


class _EncounterContextCache:
    """Thread-safe bounded in-memory LRU+TTL cache for EncounterClinicalContext entries."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, bool, str], _EncounterCacheEntry] = OrderedDict()

    def get(self, key: tuple[str, bool, str], ttl_sec: int) -> Optional[_EncounterCacheEntry]:
        if ttl_sec <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if now - entry.created_at_mono >= ttl_sec:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return entry

    def set(self, key: tuple[str, bool, str], entry: _EncounterCacheEntry, max_size: int) -> None:
        if max_size <= 0:
            return
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > max_size:
                self._entries.popitem(last=False)

    def invalidate_encounter(self, encounter_id: str) -> None:
        clean_id = (encounter_id or "").strip()
        if not clean_id:
            return
        with self._lock:
            stale_keys = [k for k in self._entries if k[0] == clean_id]
            for k in stale_keys:
                del self._entries[k]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_ENCOUNTER_CONTEXT_CACHE = _EncounterContextCache()


def invalidate_encounter_context_cache(encounter_ids: Optional[Sequence[str]] = None) -> None:
    """Invalidate specific Encounter IDs (or clear the entire cache when encounter_ids is None)."""
    if encounter_ids is None:
        _ENCOUNTER_CONTEXT_CACHE.clear()
        return
    for enc_id in encounter_ids:
        _ENCOUNTER_CONTEXT_CACHE.invalidate_encounter(enc_id)


def _is_encounter_accessible(
    owning_group_ids: frozenset[str],
    fallback_group_ids: frozenset[str],
    accessible_group_ids: Optional[Sequence[str]],
) -> bool:
    """Apply strict Encounter group scoping, falling back to linked Study/Patient groups only when unlinked."""
    if accessible_group_ids is None:
        return True
    allowed = set(accessible_group_ids)
    if not allowed:
        return False
    if owning_group_ids:
        return bool(owning_group_ids.intersection(allowed))
    return bool(fallback_group_ids.intersection(allowed))


_LABEL_TO_FHIR_RESOURCE_TYPE: dict[str, str] = {
    "FHIR_Patient": "Patient",
    "Encounter": "Encounter",
    "Condition": "Condition",
    "Observation": "Observation",
    "Procedure": "Procedure",
    "ImagingStudy": "ImagingStudy",
    "ServiceRequest": "ServiceRequest",
    "DiagnosticReport": "DiagnosticReport",
    "Location": "Location",
    "Organization": "Organization",
    "Practitioner": "Practitioner",
}


def _make_fhir_ref(label_or_type: str, resource_id: str) -> str:
    res_type = _LABEL_TO_FHIR_RESOURCE_TYPE.get(label_or_type, label_or_type)
    return f"{res_type}/{resource_id}"


def _to_iso_string(value: Any) -> Optional[str]:
    """Convert Neo4j temporal types, Python date/datetime, or strings into ISO 8601 strings."""
    if value is None:
        return None
    if hasattr(value, "iso_format") and callable(value.iso_format):
        return str(value.iso_format())
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _to_iso_string_list(values: Optional[Sequence[Any]]) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    for v in values:
        iso = _to_iso_string(v)
        if iso:
            out.append(iso)
    return out


class _XHTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def _strip_xhtml(html_text: Optional[str]) -> Optional[str]:
    if not html_text or not isinstance(html_text, str):
        return None
    parser = _XHTMLTextExtractor()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        cleaned = re.sub(r"<[^>]+>", " ", html_text)
        cleaned = " ".join(cleaned.split())
        return cleaned or None
    text = parser.get_text().strip()
    return text or None


_HTML_ALLOWED_TAGS = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "div",
        "span",
        "br",
        "hr",
        "b",
        "strong",
        "i",
        "em",
        "u",
        "s",
        "sub",
        "sup",
        "small",
        "pre",
        "code",
        "blockquote",
        "ul",
        "ol",
        "li",
        "dl",
        "dt",
        "dd",
        "table",
        "caption",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
        "colgroup",
        "col",
        "a",
    }
)
_HTML_VOID_TAGS = frozenset({"br", "hr", "col"})
_HTML_DROP_CONTENT_TAGS = frozenset(
    {
        "script",
        "style",
        "iframe",
        "frameset",
        "object",
        "applet",
        "noembed",
        "noframes",
        "noscript",
        "template",
        "svg",
        "math",
        "title",
        "head",
        "textarea",
        "xmp",
        "form",
        "select",
        "option",
        "button",
    }
)
_HTML_ALLOWED_SCOPES = frozenset({"row", "col", "rowgroup", "colgroup"})
_HTML_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "mailto"})


def _sanitize_html_url(raw_url: str) -> Optional[str]:
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    probe = re.sub(r"[\x00-\x20\x7f]+", "", cleaned)
    if probe.startswith("//"):
        return None
    parsed = urlsplit(probe)
    if parsed.scheme.lower() not in _HTML_ALLOWED_URL_SCHEMES:
        return None
    return cleaned


class _SafeHTMLSanitizer(HTMLParser):
    """Strict allowlist HTML serializer for untrusted clinical report HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._open_tags: list[str] = []
        self._drop_stack: list[str] = []

    def _sanitize_attrs(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> list[tuple[str, str]]:
        safe: list[tuple[str, str]] = []
        has_href = False
        for name, raw_val in attrs:
            if not name or raw_val is None:
                continue
            attr = name.lower().strip()
            val = raw_val.strip()
            if tag in ("th", "td"):
                if attr in ("colspan", "rowspan") and val.isdigit():
                    safe.append((attr, val))
                elif attr == "scope" and val.lower() in _HTML_ALLOWED_SCOPES:
                    safe.append((attr, val.lower()))
            elif tag in ("colgroup", "col") and attr == "span" and val.isdigit():
                safe.append((attr, val))
            elif tag == "ol" and attr == "start" and val.isdigit():
                safe.append((attr, val))
            elif tag == "a" and attr == "href":
                safe_url = _sanitize_html_url(val)
                if safe_url is not None:
                    safe.append(("href", safe_url))
                    has_href = True
        if tag == "a" and has_href:
            safe.append(("rel", "noopener noreferrer"))
        return safe

    def _format_start_tag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> str:
        safe_attrs = self._sanitize_attrs(tag, attrs)
        if not safe_attrs:
            return f"<{tag}>"
        rendered = " ".join(f'{k}="{html.escape(v, quote=True)}"' for k, v in safe_attrs)
        return f"<{tag} {rendered}>"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        lower = tag.lower()
        if lower in _HTML_DROP_CONTENT_TAGS:
            self._drop_stack.append(lower)
            return
        if self._drop_stack or lower not in _HTML_ALLOWED_TAGS:
            return
        self._out.append(self._format_start_tag(lower, attrs))
        if lower not in _HTML_VOID_TAGS:
            self._open_tags.append(lower)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        lower = tag.lower()
        if self._drop_stack or lower in _HTML_DROP_CONTENT_TAGS or lower not in _HTML_ALLOWED_TAGS:
            return
        self._out.append(self._format_start_tag(lower, attrs))
        if lower not in _HTML_VOID_TAGS:
            self._out.append(f"</{lower}>")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._drop_stack:
            if lower in self._drop_stack:
                while self._drop_stack:
                    if self._drop_stack.pop() == lower:
                        break
            return
        if lower not in _HTML_ALLOWED_TAGS or lower in _HTML_VOID_TAGS:
            return
        if lower in self._open_tags:
            while self._open_tags:
                popped = self._open_tags.pop()
                self._out.append(f"</{popped}>")
                if popped == lower:
                    break

    def handle_data(self, data: str) -> None:
        if self._drop_stack:
            return
        self._out.append(html.escape(data, quote=False))

    def get_sanitized(self) -> str:
        while self._open_tags:
            self._out.append(f"</{self._open_tags.pop()}>")
        return "".join(self._out).strip()


def _sanitize_html_content(html_text: Optional[str]) -> str:
    """Sanitize untrusted HTML report content using a strict tag/attribute allowlist."""
    if not html_text or not isinstance(html_text, str):
        return ""
    sanitizer = _SafeHTMLSanitizer()
    sanitizer.feed(html_text)
    sanitizer.close()
    return sanitizer.get_sanitized()


def _clean_base64_str(raw_b64: str) -> str:
    stripped = re.sub(r"^data:[^;]+;base64,", "", raw_b64.strip())
    return "".join(stripped.split())


def _estimate_b64_size_bytes(raw_b64: str) -> Optional[int]:
    clean = _clean_base64_str(raw_b64)
    if not clean:
        return 0
    padding = 2 if clean.endswith("==") else (1 if clean.endswith("=") else 0)
    return max((len(clean) * 3) // 4 - padding, 0)


def _parse_resource_json(props: Mapping[str, Any]) -> dict[str, Any]:
    raw_str = props.get("resource")
    if not raw_str or not isinstance(raw_str, str):
        return {}
    try:
        parsed = json.loads(raw_str)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _short_macros(values: Any) -> list[str]:
    if not values:
        return []
    seq = [values] if isinstance(values, str) else values
    out: list[str] = []
    seen: set[str] = set()
    for v in seq:
        formatted = format_coding_macro_short(v) if isinstance(v, str) else ""
        if formatted and formatted not in seen:
            seen.add(formatted)
            out.append(formatted)
    return out


def _short_from_json_or_macro(raw_field: Any, macro_field: Any) -> list[str]:
    if raw_field:
        formatted = format_codeable_concept_short(raw_field)
        if formatted:
            return formatted
    return _short_macros(macro_field)


def _clean_ref(value: Any, default_type: Optional[str] = None) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, Mapping):
        raw_ref = value.get("reference")
        if not isinstance(raw_ref, str) or not raw_ref.strip():
            return None
        return _normalize_reference_target(raw_ref.strip(), default_type=default_type)
    if isinstance(value, str):
        return _normalize_reference_target(value, default_type=default_type)
    return None


def _clean_refs(values: Any, default_type: Optional[str] = None) -> list[str]:
    if not values:
        return []
    seq = [values] if isinstance(values, (str, Mapping)) else values
    out: list[str] = []
    seen: set[str] = set()
    for item in seq:
        ref = _clean_ref(item, default_type=default_type)
        if ref and ref not in seen:
            seen.add(ref)
            out.append(ref)
    return out


def _extract_notes(raw: Mapping[str, Any]) -> list[str]:
    notes_raw = raw.get("note") or []
    out: list[str] = []
    for n in notes_raw:
        if isinstance(n, Mapping):
            txt = str(n.get("text") or "").strip()
            if txt:
                out.append(txt)
    return out


def _extract_concept_text(raw_field: Any) -> Optional[str]:
    if isinstance(raw_field, Mapping):
        txt = str(raw_field.get("text") or "").strip()
        return txt or None
    if isinstance(raw_field, Sequence) and not isinstance(raw_field, (str, bytes)):
        for item in raw_field:
            if isinstance(item, Mapping):
                txt = str(item.get("text") or "").strip()
                if txt:
                    return txt
    return None


def _clean_identifiers_list(values: Any) -> list[str]:
    """Return concise identifier strings (dropping redundant empty-system '|value' duplicates when full exists)."""
    if not values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    full_values: set[str] = set()
    for v in values:
        if not isinstance(v, str):
            continue
        if "|" in v:
            sys_part, val_part = v.split("|", 1)
            if sys_part and val_part:
                full_values.add(val_part)
    for v in values:
        if not isinstance(v, str):
            continue
        if v.endswith("|"):
            continue
        if v.startswith("|") and v[1:] in full_values:
            continue
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _format_quantity_parts(q: Any) -> tuple[Optional[float], Optional[str], Optional[str]]:
    if not isinstance(q, Mapping):
        return None, None, None
    raw_val = q.get("value")
    val_float: Optional[float] = float(raw_val) if isinstance(raw_val, (int, float)) else None
    unit_str = str(q.get("unit") or q.get("code") or "").strip() or None
    if val_float is None:
        return None, unit_str, None
    comp = str(q.get("comparator") or "").strip()
    summary = f"{comp}{val_float:g}" + (f" {unit_str}" if unit_str else "")
    return val_float, unit_str, summary


def _format_reference_ranges(raw_ranges: Any) -> list[str]:
    if not isinstance(raw_ranges, Sequence) or isinstance(raw_ranges, (str, bytes)):
        return []
    out: list[str] = []
    for rr in raw_ranges:
        if not isinstance(rr, Mapping):
            continue
        text = str(rr.get("text") or "").strip()
        if text:
            out.append(text)
            continue
        _, low_unit, low_sum = _format_quantity_parts(rr.get("low"))
        _, high_unit, high_sum = _format_quantity_parts(rr.get("high"))
        if low_sum and high_sum:
            if low_unit and high_unit and low_unit == high_unit:
                low_num = low_sum[: -len(low_unit)].strip()
                out.append(f"{low_num}-{high_sum}")
            else:
                out.append(f"{low_sum} - {high_sum}")
        elif low_sum:
            out.append(f">= {low_sum}")
        elif high_sum:
            out.append(f"<= {high_sum}")
    return out


def _base_summary_kwargs(label: str, props: Mapping[str, Any]) -> dict[str, Any]:
    res_type = _LABEL_TO_FHIR_RESOURCE_TYPE.get(label, label)
    res_id = str(props.get("resource_id") or "")
    return {
        "id": str(props.get("id") or ""),
        "resource_type": res_type,
        "resource_id": res_id,
        "fhir_ref": _make_fhir_ref(label, res_id),
        "status": str(props["status"]) if props.get("status") is not None else None,
        "test_id": str(props["test_id"]) if props.get("test_id") is not None else None,
        "resource_uri": str(props["resourceUri"]) if props.get("resourceUri") is not None else None,
    }


def _build_patient_summary(props: Mapping[str, Any]) -> PatientSummary:
    raw = _parse_resource_json(props)
    deceased: Optional[str] = None
    if raw.get("deceasedDateTime") is not None:
        deceased = _to_iso_string(raw.get("deceasedDateTime"))
    elif raw.get("deceasedBoolean") is True:
        deceased = "true"
    elif raw.get("deceasedBoolean") is False:
        deceased = "false"
    return PatientSummary(
        **_base_summary_kwargs("FHIR_Patient", props),
        name=[str(n) for n in (props.get("name") or []) if n],
        gender=str(props["gender"]) if props.get("gender") is not None else None,
        birth_date=_to_iso_string(props.get("birthDate") or raw.get("birthDate")),
        active=props.get("active") if isinstance(props.get("active"), bool) else raw.get("active"),
        identifiers=_clean_identifiers_list(props.get("identifiers")),
        managing_organization=_clean_ref(
            props.get("managingOrganization") or raw.get("managingOrganization"),
            default_type="Organization",
        ),
        deceased=deceased,
    )


def _build_encounter_summary(props: Mapping[str, Any]) -> EncounterSummary:
    raw = _parse_resource_json(props)
    class_raw = raw.get("class")
    class_short: Optional[str] = None
    if isinstance(class_raw, Mapping):
        cls_list = format_codeable_concept_short(class_raw)
        class_short = cls_list[0] if cls_list else None
    elif props.get("class"):
        class_short = format_coding_macro_short(str(props["class"])) or None

    participants: list[EncounterParticipantSummary] = []
    for p in raw.get("participant") or []:
        if not isinstance(p, Mapping):
            continue
        p_period = p.get("period") if isinstance(p.get("period"), Mapping) else {}
        participants.append(
            EncounterParticipantSummary(
                types=format_codeable_concept_short(p.get("type")),
                individual=_clean_ref(p.get("individual")),
                period_start=_to_iso_string(p_period.get("start")),
                period_end=_to_iso_string(p_period.get("end")),
            )
        )
    if not participants and props.get("participantIndividual"):
        for ind in props.get("participantIndividual") or []:
            participants.append(EncounterParticipantSummary(individual=_clean_ref(ind)))

    period_raw = raw.get("period") if isinstance(raw.get("period"), Mapping) else {}
    hosp_raw = raw.get("hospitalization") if isinstance(raw.get("hospitalization"), Mapping) else {}

    return EncounterSummary(
        **_base_summary_kwargs("Encounter", props),
        class_code=class_short,
        types=_short_from_json_or_macro(raw.get("type"), props.get("type")),
        reason_codes=format_codeable_concept_short(raw.get("reasonCode")),
        subject=_clean_ref(props.get("subject") or raw.get("subject"), default_type="Patient"),
        period_start=_to_iso_string(props.get("periodStart") or period_raw.get("start")),
        period_end=_to_iso_string(props.get("periodEnd") or period_raw.get("end")),
        participants=participants,
        locations=_clean_refs(props.get("location"), default_type="Location"),
        service_provider=_clean_ref(
            props.get("serviceProvider") or raw.get("serviceProvider"),
            default_type="Organization",
        ),
        hospitalization_discharge_disposition=format_codeable_concept_short(hosp_raw.get("dischargeDisposition")),
    )


def _build_condition_summary(props: Mapping[str, Any]) -> ConditionSummary:
    raw = _parse_resource_json(props)
    return ConditionSummary(
        **_base_summary_kwargs("Condition", props),
        clinical_status=_short_from_json_or_macro(raw.get("clinicalStatus"), props.get("clinicalStatus")),
        verification_status=_short_from_json_or_macro(raw.get("verificationStatus"), props.get("verificationStatus")),
        categories=_short_from_json_or_macro(raw.get("category"), props.get("category")),
        codes=_short_from_json_or_macro(raw.get("code"), props.get("code")),
        code_text=_extract_concept_text(raw.get("code")),
        subject=_clean_ref(props.get("subject") or raw.get("subject"), default_type="Patient"),
        encounter=_clean_ref(props.get("encounter") or raw.get("encounter"), default_type="Encounter"),
        onset_datetime=_to_iso_string(props.get("onsetDateTime") or raw.get("onsetDateTime")),
        abatement_datetime=_to_iso_string(props.get("abatementDateTime") or raw.get("abatementDateTime")),
        recorded_date=_to_iso_string(props.get("recordedDate") or raw.get("recordedDate")),
        severity=format_codeable_concept_short(raw.get("severity")),
        body_sites=format_codeable_concept_short(raw.get("bodySite")),
        notes=_extract_notes(raw),
    )


def _build_observation_summary(props: Mapping[str, Any]) -> ObservationSummary:
    raw = _parse_resource_json(props)
    codes_short = _short_from_json_or_macro(raw.get("code"), props.get("code"))
    code_text = _extract_concept_text(raw.get("code"))

    numeric_values: list[CodedQuantitySummary] = []
    node_codes = props.get("codes") or []
    node_vals = props.get("numericValues") or []
    node_units = props.get("units") or []
    if node_codes and node_vals and node_units and len(node_codes) == len(node_vals) == len(node_units):
        for c_macro, n_val, u_macro in zip(node_codes, node_vals, node_units):
            u_short = format_coding_macro_short(u_macro) if isinstance(u_macro, str) else None
            # Strip trailing parenthetical code if unit display already clear
            c_short = format_coding_macro_short(c_macro) if isinstance(c_macro, str) else None
            numeric_values.append(
                CodedQuantitySummary(
                    code=c_short or None,
                    value=float(n_val) if isinstance(n_val, (int, float)) else None,
                    unit=u_short or None,
                )
            )

    value_string = str(raw["valueString"]).strip() if raw.get("valueString") is not None else None
    if not value_string and props.get("text") and str(props["text"]).strip() != (code_text or "").strip():
        value_string = str(props["text"]).strip()
    value_cc = format_codeable_concept_short(raw.get("valueCodeableConcept"))

    value_summary: Optional[str] = None
    if "valueQuantity" in raw:
        _, _, q_sum = _format_quantity_parts(raw.get("valueQuantity"))
        value_summary = q_sum
    elif numeric_values and numeric_values[0].value is not None:
        first_q = numeric_values[0]
        value_summary = f"{first_q.value:g}" + (f" {first_q.unit}" if first_q.unit else "")
    elif value_string:
        value_summary = value_string
    elif value_cc:
        value_summary = "; ".join(value_cc)
    elif raw.get("valueBoolean") is not None:
        value_summary = str(raw.get("valueBoolean"))
    elif raw.get("valueInteger") is not None:
        value_summary = str(raw.get("valueInteger"))

    components: list[ObservationComponentSummary] = []
    for comp in raw.get("component") or []:
        if not isinstance(comp, Mapping):
            continue
        c_val, c_unit, c_q_sum = _format_quantity_parts(comp.get("valueQuantity"))
        c_str = str(comp["valueString"]).strip() if comp.get("valueString") is not None else None
        c_cc = format_codeable_concept_short(comp.get("valueCodeableConcept"))
        c_summary = c_q_sum or c_str or ("; ".join(c_cc) if c_cc else None)
        components.append(
            ObservationComponentSummary(
                codes=format_codeable_concept_short(comp.get("code")),
                value_summary=c_summary,
                numeric_value=c_val,
                unit=c_unit,
                value_string=c_str,
                value_codeable_concept=c_cc,
                interpretations=format_codeable_concept_short(comp.get("interpretation")),
                reference_ranges=_format_reference_ranges(comp.get("referenceRange")),
            )
        )

    eff_dt = raw.get("effectiveDateTime")
    if eff_dt is None and isinstance(raw.get("effectivePeriod"), Mapping):
        eff_dt = raw["effectivePeriod"].get("start")

    return ObservationSummary(
        **_base_summary_kwargs("Observation", props),
        categories=format_codeable_concept_short(raw.get("category")),
        codes=codes_short,
        code_text=code_text or (str(props["text"]).strip() if not value_string and props.get("text") else None),
        value_summary=value_summary,
        value_string=value_string,
        value_codeable_concept=value_cc,
        numeric_values=numeric_values,
        components=components,
        body_sites=_short_from_json_or_macro(raw.get("bodySite"), props.get("bodySite")),
        interpretations=format_codeable_concept_short(raw.get("interpretation")),
        reference_ranges=_format_reference_ranges(raw.get("referenceRange")),
        effective_datetime=_to_iso_string(eff_dt),
        issued=_to_iso_string(raw.get("issued")),
        subject=_clean_ref(props.get("subject") or raw.get("subject"), default_type="Patient"),
        encounter=_clean_ref(props.get("encounter") or raw.get("encounter"), default_type="Encounter"),
        based_on=_clean_refs(props.get("basedOn") or raw.get("basedOn"), default_type="ServiceRequest"),
        performers=_clean_refs(props.get("performer") or raw.get("performer")),
        notes=_extract_notes(raw),
    )


def _build_procedure_summary(props: Mapping[str, Any]) -> ProcedureSummary:
    raw = _parse_resource_json(props)
    perf_period = raw.get("performedPeriod") if isinstance(raw.get("performedPeriod"), Mapping) else {}
    return ProcedureSummary(
        **_base_summary_kwargs("Procedure", props),
        categories=_short_from_json_or_macro(raw.get("category"), props.get("category")),
        codes=_short_from_json_or_macro(raw.get("code"), props.get("code")),
        code_text=_extract_concept_text(raw.get("code")),
        reason_codes=_short_from_json_or_macro(raw.get("reasonCode"), props.get("reasonCode")),
        reason_code_text=_extract_concept_text(raw.get("reasonCode")),
        body_sites=_short_from_json_or_macro(raw.get("bodySite"), props.get("bodySite")),
        body_site_text=_extract_concept_text(raw.get("bodySite")),
        performed_datetime=_to_iso_string(props.get("performedDateTime") or raw.get("performedDateTime")),
        performed_period_start=_to_iso_string(perf_period.get("start")),
        performed_period_end=_to_iso_string(perf_period.get("end")),
        outcome=format_codeable_concept_short(raw.get("outcome")),
        performers=_clean_refs(props.get("performer")),
        recorder=_clean_ref(props.get("recorder") or raw.get("recorder")),
        asserter=_clean_ref(props.get("asserter") or raw.get("asserter")),
        location=_clean_ref(props.get("location") or raw.get("location"), default_type="Location"),
        based_on=_clean_refs(props.get("basedOn") or raw.get("basedOn"), default_type="ServiceRequest"),
        part_of=_clean_refs(props.get("partOf") or raw.get("partOf")),
        reports=_clean_refs(props.get("report") or raw.get("report"), default_type="DiagnosticReport"),
        subject=_clean_ref(props.get("subject") or raw.get("subject"), default_type="Patient"),
        encounter=_clean_ref(props.get("encounter") or raw.get("encounter"), default_type="Encounter"),
        notes=_extract_notes(raw),
    )


def _build_imaging_study_summary(props: Mapping[str, Any]) -> ImagingStudySummary:
    raw = _parse_resource_json(props)
    num_series = raw.get("numberOfSeries")
    num_instances = raw.get("numberOfInstances")
    if num_series is None and props.get("seriesUid"):
        num_series = len(props["seriesUid"])
    if num_instances is None and props.get("instanceUid"):
        num_instances = len(props["instanceUid"])
    return ImagingStudySummary(
        **_base_summary_kwargs("ImagingStudy", props),
        study_uid=str(props["studyUid"]) if props.get("studyUid") is not None else None,
        series_uids=[str(u) for u in (props.get("seriesUid") or []) if u],
        instance_uids=[str(u) for u in (props.get("instanceUid") or []) if u],
        identifiers=_clean_identifiers_list(props.get("identifiers")),
        started=_to_iso_string(props.get("started") or raw.get("started")),
        description=str(raw["description"]).strip() if raw.get("description") is not None else None,
        procedure_codes=_short_from_json_or_macro(raw.get("procedureCode"), props.get("procedureCode")),
        procedure_code_text=str(props["procedureCodeText"]).strip()
        if props.get("procedureCodeText")
        else _extract_concept_text(raw.get("procedureCode")),
        modalities=_short_macros(props.get("seriesModality")),
        body_sites=_short_macros(props.get("bodySite")),
        number_of_series=int(num_series) if isinstance(num_series, int) else None,
        number_of_instances=int(num_instances) if isinstance(num_instances, int) else None,
        location=_clean_ref(props.get("location") or raw.get("location"), default_type="Location"),
        based_on=_clean_refs(props.get("basedOn") or raw.get("basedOn"), default_type="ServiceRequest"),
        reason_codes=format_codeable_concept_short(raw.get("reasonCode")),
        series_started=_to_iso_string_list(props.get("seriesStarted")),
        subject=_clean_ref(props.get("subject") or raw.get("subject"), default_type="Patient"),
        encounter=_clean_ref(props.get("encounter") or raw.get("encounter"), default_type="Encounter"),
    )


def _build_service_request_summary(props: Mapping[str, Any]) -> ServiceRequestSummary:
    raw = _parse_resource_json(props)
    occ_period = raw.get("occurrencePeriod") if isinstance(raw.get("occurrencePeriod"), Mapping) else {}
    code_text_prop = str(props["codeText"]).strip() if props.get("codeText") else None
    body_site_text_prop = str(props["bodySiteText"]).strip() if props.get("bodySiteText") else None
    return ServiceRequestSummary(
        **_base_summary_kwargs("ServiceRequest", props),
        intent=str(props["intent"]) if props.get("intent") is not None else None,
        priority=str(props["priority"]) if props.get("priority") is not None else None,
        identifiers=_clean_identifiers_list(props.get("identifiers")),
        categories=_short_from_json_or_macro(raw.get("category"), props.get("category")),
        codes=_short_from_json_or_macro(raw.get("code"), props.get("code")),
        code_text=code_text_prop or _extract_concept_text(raw.get("code")),
        reason_codes=_short_from_json_or_macro(raw.get("reasonCode"), props.get("reasonCode")),
        reason_code_text=_extract_concept_text(raw.get("reasonCode")),
        body_sites=_short_from_json_or_macro(raw.get("bodySite"), props.get("bodySite")),
        body_site_text=body_site_text_prop or _extract_concept_text(raw.get("bodySite")),
        occurrence_datetime=_to_iso_string(props.get("occurrenceDateTime") or raw.get("occurrenceDateTime")),
        occurrence_period_start=_to_iso_string(occ_period.get("start")),
        occurrence_period_end=_to_iso_string(occ_period.get("end")),
        authored_on=_to_iso_string(props.get("authoredOn") or raw.get("authoredOn")),
        requester=_clean_ref(props.get("requester") or raw.get("requester")),
        patient_instruction=str(props["patientInstruction"]).strip()
        if props.get("patientInstruction")
        else (str(raw["patientInstruction"]).strip() if raw.get("patientInstruction") else None),
        supporting_info=_clean_refs(props.get("supportingInfo") or raw.get("supportingInfo")),
        notes=_extract_notes(raw),
        subject=_clean_ref(props.get("subject") or raw.get("subject"), default_type="Patient"),
        encounter=_clean_ref(props.get("encounter") or raw.get("encounter"), default_type="Encounter"),
    )


def _build_diagnostic_report_summary(props: Mapping[str, Any]) -> DiagnosticReportSummary:
    raw = _parse_resource_json(props)
    conclusion = str(props["conclusion"]).strip() if props.get("conclusion") else None
    if not conclusion and raw.get("conclusion"):
        conclusion = str(raw["conclusion"]).strip()

    raw_forms = raw.get("presentedForm")
    forms_to_inspect: list[Mapping[str, Any]] = []
    if isinstance(raw_forms, Sequence) and not isinstance(raw_forms, (str, bytes)):
        forms_to_inspect = [f for f in raw_forms if isinstance(f, Mapping)]
    elif props.get("presentedFormData"):
        forms_to_inspect = [{"data": d} for d in (props.get("presentedFormData") or []) if isinstance(d, str)]

    attachments: list[DiagnosticReportAttachment] = []
    plain_texts: list[str] = []
    has_binary = False
    has_html = False

    for form in forms_to_inspect:
        from gosmart_graphite.service.diagnostic_report_service import DiagnosticReportService

        title = str(form.get("title")).strip() if form.get("title") else None
        declared_ct = str(form.get("contentType")).strip() if form.get("contentType") else None
        url = str(form.get("url")).strip() if form.get("url") else None
        raw_data = form.get("data")

        if isinstance(raw_data, (bytes, bytearray)):
            raw_data = base64.b64encode(raw_data).decode("ascii")

        if isinstance(raw_data, str) and raw_data.strip():
            size_bytes = _estimate_b64_size_bytes(raw_data)
            detected_mime, decoded_text = DiagnosticReportService._detect_attachment_type(raw_data)
            if detected_mime == "text/plain" and decoded_text:
                plain_texts.append(decoded_text)
                attachments.append(
                    DiagnosticReportAttachment(
                        title=title,
                        content_type="text/plain",
                        declared_content_type=declared_ct,
                        is_binary=False,
                        decoded=True,
                        size_bytes=size_bytes,
                        url=url,
                    )
                )
            elif detected_mime == "text/html" and decoded_text:
                sanitized_html = _sanitize_html_content(decoded_text)
                has_html = True
                attachments.append(
                    DiagnosticReportAttachment(
                        title=title,
                        content_type="text/html",
                        declared_content_type=declared_ct,
                        is_binary=False,
                        decoded=True,
                        size_bytes=size_bytes,
                        url=url,
                        html_content=sanitized_html or None,
                        note=None if sanitized_html else "HTML attachment contained no safe renderable content",
                    )
                )
            else:
                is_binary = detected_mime not in ("application/rtf", "application/xml")
                if is_binary:
                    has_binary = True
                note = (
                    f"Binary attachment ({detected_mime}) not decoded"
                    if is_binary
                    else f"Attachment ({detected_mime}) not decoded"
                )
                attachments.append(
                    DiagnosticReportAttachment(
                        title=title,
                        content_type=detected_mime,
                        declared_content_type=declared_ct,
                        is_binary=is_binary,
                        decoded=False,
                        size_bytes=size_bytes,
                        url=url,
                        note=note,
                    )
                )
        else:
            effective_ct = (declared_ct or "application/octet-stream").split(";", 1)[0].strip().lower()
            is_binary = not effective_ct.startswith("text/")
            if is_binary:
                has_binary = True
            attachments.append(
                DiagnosticReportAttachment(
                    title=title,
                    content_type=effective_ct or "application/octet-stream",
                    declared_content_type=declared_ct,
                    is_binary=is_binary,
                    decoded=False,
                    size_bytes=int(form["size"]) if isinstance(form.get("size"), int) else None,
                    url=url,
                    note="External attachment URL not fetched" if url else "Attachment payload absent",
                )
            )

    findings: Optional[str] = None
    if plain_texts:
        from gosmart_graphite.service.diagnostic_report_service import DiagnosticReportService, ReportTexts

        stub_report = DiagnosticReport.model_validate(
            {
                "status": str(props.get("status") or "unknown"),
                "code": {"text": "report"},
                "conclusion": conclusion,
            }
        )
        extracted = DiagnosticReportService._extract_sections(
            ReportTexts(report=stub_report),
            "\n\n".join(plain_texts),
        )
        findings = extracted.findings or None
        if not conclusion and extracted.conclusion:
            conclusion = extracted.conclusion

    text_div = props.get("textDiv") or (
        (raw.get("text") or {}).get("div") if isinstance(raw.get("text"), Mapping) else None
    )
    narrative_text = _strip_xhtml(text_div)

    return DiagnosticReportSummary(
        **_base_summary_kwargs("DiagnosticReport", props),
        categories=_short_from_json_or_macro(raw.get("category"), props.get("category")),
        codes=_short_from_json_or_macro(raw.get("code"), props.get("code")),
        code_text=_extract_concept_text(raw.get("code")),
        effective_datetime=_to_iso_string(props.get("effectiveDateTime") or raw.get("effectiveDateTime")),
        issued=_to_iso_string(props.get("issued") or raw.get("issued")),
        conclusion=conclusion,
        conclusion_codes=format_codeable_concept_short(raw.get("conclusionCode")),
        findings=findings,
        narrative_text=narrative_text,
        attachments=attachments,
        has_binary_attachment=has_binary,
        has_html_attachment=has_html,
        performers=_clean_refs(props.get("performer") or raw.get("performer")),
        results=_clean_refs(props.get("result") or raw.get("result"), default_type="Observation"),
        based_on=_clean_refs(props.get("basedOn") or raw.get("basedOn"), default_type="ServiceRequest"),
        imaging_studies=_clean_refs(props.get("imagingStudy") or raw.get("imagingStudy"), default_type="ImagingStudy"),
        subject=_clean_ref(props.get("subject") or raw.get("subject"), default_type="Patient"),
        encounter=_clean_ref(props.get("encounter") or raw.get("encounter"), default_type="Encounter"),
    )


def _build_location_summary(props: Mapping[str, Any]) -> LocationSummary:
    raw = _parse_resource_json(props)
    op_short = format_coding_macro_short(str(props["operationalStatus"])) if props.get("operationalStatus") else None
    phys_short = format_coding_macro_short(str(props["physicalType"])) if props.get("physicalType") else None
    return LocationSummary(
        **_base_summary_kwargs("Location", props),
        name=str(props["name"]) if props.get("name") is not None else None,
        alias=[str(a) for a in (props.get("alias") or []) if a],
        description=str(props["description"]) if props.get("description") is not None else None,
        mode=str(props["mode"]) if props.get("mode") is not None else None,
        operational_status=op_short or None,
        types=_short_from_json_or_macro(raw.get("type"), props.get("type")),
        physical_type=phys_short or None,
        telecom=[str(t) for t in (props.get("telecom") or []) if t],
        address=str(props["address"]) if props.get("address") is not None else None,
        managing_organization=_clean_ref(props.get("managingOrganization"), default_type="Organization"),
        part_of=_clean_ref(props.get("partOf"), default_type="Location"),
    )


def _build_organization_summary(props: Mapping[str, Any]) -> OrganizationSummary:
    raw = _parse_resource_json(props)
    return OrganizationSummary(
        **_base_summary_kwargs("Organization", props),
        name=str(props["name"]) if props.get("name") is not None else None,
        alias=[str(a) for a in (props.get("alias") or []) if a],
        active=props.get("active") if isinstance(props.get("active"), bool) else raw.get("active"),
        types=_short_from_json_or_macro(raw.get("type"), props.get("type")),
        identifiers=_clean_identifiers_list(props.get("identifiers")),
        telecom=[str(t) for t in (props.get("telecom") or []) if t],
        address=[str(a) for a in (props.get("address") or []) if a],
        part_of=_clean_ref(props.get("partOf"), default_type="Organization"),
    )


def _build_practitioner_summary(props: Mapping[str, Any]) -> PractitionerSummary:
    raw = _parse_resource_json(props)
    return PractitionerSummary(
        **_base_summary_kwargs("Practitioner", props),
        name=[str(n) for n in (props.get("name") or []) if n],
        active=props.get("active") if isinstance(props.get("active"), bool) else raw.get("active"),
        gender=str(props["gender"]) if props.get("gender") is not None else None,
        birth_date=_to_iso_string(props.get("birthDate") or raw.get("birthDate")),
        identifiers=_clean_identifiers_list(props.get("identifiers")),
        telecom=[str(t) for t in (props.get("telecom") or []) if t],
        address=[str(a) for a in (props.get("address") or []) if a],
        qualification_codes=_short_macros(props.get("qualificationCode")),
        qualification_issuers=_clean_refs(props.get("qualificationIssuer"), default_type="Organization"),
        communication=_short_macros(props.get("communication")),
        specialties=_short_macros(props.get("specialty")),
        organizations=_clean_refs(props.get("organization"), default_type="Organization"),
    )


def _compute_context_counts(ctx: EncounterClinicalContext) -> dict[str, int]:
    return {
        "patient": 1 if ctx.patient is not None else 0,
        "conditions": len(ctx.conditions),
        "observations": len(ctx.observations),
        "procedures": len(ctx.procedures),
        "imaging_studies": len(ctx.imaging_studies),
        "service_requests": len(ctx.service_requests),
        "diagnostic_reports": len(ctx.diagnostic_reports),
        "locations": len(ctx.locations),
        "organizations": len(ctx.organizations),
        "practitioners": len(ctx.practitioners),
    }


def _normalize_context_resource_types(
    resource_types: Optional[Sequence[str]],
) -> Optional[frozenset[FHIRResourceContextType]]:
    if not resource_types:
        return None
    by_lower = {member.value.lower(): member for member in FHIRResourceContextType}
    selected: set[FHIRResourceContextType] = set()
    for raw_type in resource_types:
        if not isinstance(raw_type, str) or not raw_type.strip():
            continue
        cleaned = raw_type.strip().lower()
        if cleaned == "fhir_patient":
            cleaned = "patient"
        matched = by_lower.get(cleaned)
        if matched is None:
            valid = ", ".join(m.value for m in FHIRResourceContextType)
            raise ValueError(f"Unsupported resource_type '{raw_type}'. Expected one of: {valid}")
        selected.add(matched)
    return frozenset(selected) if selected else None


def _slice_encounter_context(
    ctx: EncounterClinicalContext,
    selected_types: Optional[frozenset[FHIRResourceContextType]],
) -> EncounterClinicalContext:
    if not selected_types:
        ctx.counts = _compute_context_counts(ctx)
        return ctx
    sliced = EncounterClinicalContext(
        encounter=ctx.encounter,
        patient=ctx.patient if FHIRResourceContextType.PATIENT in selected_types else None,
        conditions=ctx.conditions if FHIRResourceContextType.CONDITION in selected_types else [],
        observations=ctx.observations if FHIRResourceContextType.OBSERVATION in selected_types else [],
        procedures=ctx.procedures if FHIRResourceContextType.PROCEDURE in selected_types else [],
        imaging_studies=ctx.imaging_studies if FHIRResourceContextType.IMAGING_STUDY in selected_types else [],
        service_requests=ctx.service_requests if FHIRResourceContextType.SERVICE_REQUEST in selected_types else [],
        diagnostic_reports=ctx.diagnostic_reports
        if FHIRResourceContextType.DIAGNOSTIC_REPORT in selected_types
        else [],
        locations=ctx.locations if FHIRResourceContextType.LOCATION in selected_types else [],
        organizations=ctx.organizations if FHIRResourceContextType.ORGANIZATION in selected_types else [],
        practitioners=ctx.practitioners if FHIRResourceContextType.PRACTITIONER in selected_types else [],
        cache_hit=ctx.cache_hit,
        cached_at=ctx.cached_at,
    )
    sliced.counts = _compute_context_counts(sliced)
    return sliced


def _assemble_encounter_clinical_context(
    row: Mapping[str, Any],
    *,
    cache_hit: bool,
    cached_at: str,
) -> EncounterClinicalContext:
    enc = _build_encounter_summary(row.get("encounter_props") or {})
    pat_raw = row.get("patient_props")
    pat = _build_patient_summary(pat_raw) if isinstance(pat_raw, Mapping) and pat_raw.get("id") else None

    def _build_sorted(key: str, builder: Any) -> list[Any]:
        seen: set[str] = set()
        items: list[Any] = []
        for raw_props in row.get(key) or []:
            if not isinstance(raw_props, Mapping) or not raw_props.get("id"):
                continue
            item = builder(raw_props)
            if item.id not in seen:
                seen.add(item.id)
                items.append(item)
        items.sort(key=lambda x: x.id)
        return items

    ctx = EncounterClinicalContext(
        encounter=enc,
        patient=pat,
        conditions=_build_sorted("conditions_props", _build_condition_summary),
        observations=_build_sorted("observations_props", _build_observation_summary),
        procedures=_build_sorted("procedures_props", _build_procedure_summary),
        imaging_studies=_build_sorted("imaging_studies_props", _build_imaging_study_summary),
        service_requests=_build_sorted("service_requests_props", _build_service_request_summary),
        diagnostic_reports=_build_sorted("diagnostic_reports_props", _build_diagnostic_report_summary),
        locations=_build_sorted("locations_props", _build_location_summary),
        organizations=_build_sorted("organizations_props", _build_organization_summary),
        practitioners=_build_sorted("practitioners_props", _build_practitioner_summary),
        cache_hit=cache_hit,
        cached_at=cached_at,
    )
    ctx.counts = _compute_context_counts(ctx)
    return ctx


def _active_test_filter(var: str) -> str:
    return (
        f"({var}.Action IS NULL OR {var}.Action <> 'DELETE')\n"
        f"  AND ({var}.ExpiresAt IS NULL OR {var}.ExpiresAt > datetime({{timezone: 'UTC'}}))\n"
        "  AND (\n"
        f"    ($test_id IS NOT NULL AND $test_id <> '' AND {var}.test_id = $test_id)\n"
        "    OR (($test_id IS NULL OR $test_id = '')\n"
        f"        AND ($include_tests = true OR {var}.test_id IS NULL OR {var}.test_id = ''))\n"
        "  )"
    )


def _build_encounter_context_cypher() -> LiteralString:
    """Build single-roundtrip deterministic Encounter clinical context traversal Cypher."""
    enc_filter = _active_test_filter("enc")
    fp_filter = _active_test_filter("fp")
    c_filter = _active_test_filter("c")
    o_filter = _active_test_filter("o")
    p_filter = _active_test_filter("p")
    img_filter = _active_test_filter("img")
    sr_filter = _active_test_filter("sr")
    dr_filter = _active_test_filter("dr")
    loc_filter = _active_test_filter("loc")
    org_filter = _active_test_filter("org")
    pr_filter = _active_test_filter("pr")

    query = f"""
    MATCH (enc:Encounter {{id: $encounter_id}})
    WHERE {enc_filter}
    OPTIONAL MATCH (enc)-[rel_g:BELONGS_TO]->(g:Group)
    WHERE (rel_g.Action IS NULL OR rel_g.Action <> 'DELETE')
      AND (g.Action IS NULL OR g.Action <> 'DELETE')
      AND coalesce(g.is_active, true) = true
    WITH enc, [gid IN collect(DISTINCT g.id) WHERE gid IS NOT NULL] AS owning_group_ids
    // TODO(future): Direct Encounter traversal only for now. We may need to add
    // 1-hop (:Observation)-[:CONTAINS]->(:Observation) (hasMember) and
    // (:Observation)-[:SUPPORTS_REPORT]->(:DiagnosticReport) traversal if nested
    // observations or report-linked findings omit a direct :PERFORMED_IN -> :Encounter edge.
    CALL (enc) {{
      OPTIONAL MATCH (enc)-[r_fp:SUBJECT]->(fp:FHIR_Patient)
      WHERE (r_fp.Action IS NULL OR r_fp.Action <> 'DELETE')
        AND {fp_filter}
      WITH fp
      ORDER BY fp.id ASC
      WITH [x IN collect(DISTINCT fp) WHERE x IS NOT NULL] AS fp_nodes
      RETURN CASE WHEN size(fp_nodes) > 0 THEN properties(fp_nodes[0]) ELSE null END AS patient_props,
             fp_nodes
    }}
    CALL (enc) {{
      OPTIONAL MATCH (c:Condition)-[r_c:HAS_ENCOUNTER]->(enc)
      WHERE (r_c.Action IS NULL OR r_c.Action <> 'DELETE')
        AND {c_filter}
      RETURN [x IN collect(DISTINCT properties(c)) WHERE x IS NOT NULL] AS conditions_props
    }}
    CALL (enc) {{
      OPTIONAL MATCH (o:Observation)-[r_o:PERFORMED_IN]->(enc)
      WHERE (r_o.Action IS NULL OR r_o.Action <> 'DELETE')
        AND {o_filter}
      RETURN [x IN collect(DISTINCT properties(o)) WHERE x IS NOT NULL] AS observations_props,
             [x IN collect(DISTINCT o) WHERE x IS NOT NULL] AS obs_nodes
    }}
    CALL (enc) {{
      OPTIONAL MATCH (p:Procedure)-[r_p:PERFORMED_IN]->(enc)
      WHERE (r_p.Action IS NULL OR r_p.Action <> 'DELETE')
        AND {p_filter}
      RETURN [x IN collect(DISTINCT properties(p)) WHERE x IS NOT NULL] AS procedures_props,
             [x IN collect(DISTINCT p) WHERE x IS NOT NULL] AS proc_nodes
    }}
    CALL (enc) {{
      OPTIONAL MATCH (img:ImagingStudy)-[r_img:PERFORMED_IN]->(enc)
      WHERE (r_img.Action IS NULL OR r_img.Action <> 'DELETE')
        AND {img_filter}
      RETURN [x IN collect(DISTINCT properties(img)) WHERE x IS NOT NULL] AS imaging_studies_props,
             [x IN collect(DISTINCT img) WHERE x IS NOT NULL] AS img_nodes
    }}
    CALL (enc) {{
      OPTIONAL MATCH (sr:ServiceRequest)-[r_sr:PERFORMED_IN]->(enc)
      WHERE (r_sr.Action IS NULL OR r_sr.Action <> 'DELETE')
        AND {sr_filter}
      RETURN [x IN collect(DISTINCT properties(sr)) WHERE x IS NOT NULL] AS service_requests_props,
             [x IN collect(DISTINCT sr) WHERE x IS NOT NULL] AS sr_nodes
    }}
    CALL (enc) {{
      OPTIONAL MATCH (dr:DiagnosticReport)-[r_dr:PERFORMED_IN]->(enc)
      WHERE (r_dr.Action IS NULL OR r_dr.Action <> 'DELETE')
        AND {dr_filter}
      RETURN [x IN collect(DISTINCT properties(dr)) WHERE x IS NOT NULL] AS diagnostic_reports_props,
             [x IN collect(DISTINCT dr) WHERE x IS NOT NULL] AS dr_nodes
    }}
    CALL (enc, img_nodes, proc_nodes) {{
      UNWIND ([enc] + img_nodes + proc_nodes) AS loc_src
      OPTIONAL MATCH (loc_src)-[r_loc:PERFORMED_AT]->(loc:Location)
      WHERE (r_loc.Action IS NULL OR r_loc.Action <> 'DELETE')
        AND {loc_filter}
      RETURN [x IN collect(DISTINCT properties(loc)) WHERE x IS NOT NULL] AS locations_props
    }}
    CALL (enc) {{
      OPTIONAL MATCH (enc)-[r_sp:SERVICE_PROVIDER]->(org:Organization)
      WHERE (r_sp.Action IS NULL OR r_sp.Action <> 'DELETE')
        AND {org_filter}
      RETURN [x IN collect(DISTINCT org) WHERE x IS NOT NULL] AS orgs_sp
    }}
    CALL (fp_nodes) {{
      UNWIND CASE WHEN size(fp_nodes) = 0 THEN [null] ELSE fp_nodes END AS fp_s
      OPTIONAL MATCH (fp_s)-[r_po:PART_OF]->(org:Organization)
      WHERE fp_s IS NOT NULL
        AND (r_po.Action IS NULL OR r_po.Action <> 'DELETE')
        AND {org_filter}
      RETURN [x IN collect(DISTINCT org) WHERE x IS NOT NULL] AS orgs_po
    }}
    CALL (sr_nodes) {{
      UNWIND CASE WHEN size(sr_nodes) = 0 THEN [null] ELSE sr_nodes END AS sr_s
      OPTIONAL MATCH (org:Organization)-[r_req:REQUESTS]->(sr_s)
      WHERE sr_s IS NOT NULL
        AND (r_req.Action IS NULL OR r_req.Action <> 'DELETE')
        AND {org_filter}
      RETURN [x IN collect(DISTINCT org) WHERE x IS NOT NULL] AS orgs_req
    }}
    CALL (dr_nodes) {{
      UNWIND CASE WHEN size(dr_nodes) = 0 THEN [null] ELSE dr_nodes END AS dr_s
      OPTIONAL MATCH (org:Organization)-[r_cr:CREATES]->(dr_s)
      WHERE dr_s IS NOT NULL
        AND (r_cr.Action IS NULL OR r_cr.Action <> 'DELETE')
        AND {org_filter}
      RETURN [x IN collect(DISTINCT org) WHERE x IS NOT NULL] AS orgs_cr
    }}
    CALL (enc, obs_nodes, proc_nodes) {{
      UNWIND ([enc] + obs_nodes + proc_nodes) AS org_pf_src
      OPTIONAL MATCH (org:Organization)-[r_pf:PERFORMS]->(org_pf_src)
      WHERE (r_pf.Action IS NULL OR r_pf.Action <> 'DELETE')
        AND {org_filter}
      RETURN [x IN collect(DISTINCT org) WHERE x IS NOT NULL] AS orgs_pf
    }}
    CALL (sr_nodes) {{
      UNWIND CASE WHEN size(sr_nodes) = 0 THEN [null] ELSE sr_nodes END AS sr_p
      OPTIONAL MATCH (pr:Practitioner)-[r_pr_req:REQUESTS]->(sr_p)
      WHERE sr_p IS NOT NULL
        AND (r_pr_req.Action IS NULL OR r_pr_req.Action <> 'DELETE')
        AND {pr_filter}
      RETURN [x IN collect(DISTINCT pr) WHERE x IS NOT NULL] AS prs_req
    }}
    CALL (dr_nodes) {{
      UNWIND CASE WHEN size(dr_nodes) = 0 THEN [null] ELSE dr_nodes END AS dr_p
      OPTIONAL MATCH (pr:Practitioner)-[r_pr_cr:CREATES]->(dr_p)
      WHERE dr_p IS NOT NULL
        AND (r_pr_cr.Action IS NULL OR r_pr_cr.Action <> 'DELETE')
        AND {pr_filter}
      RETURN [x IN collect(DISTINCT pr) WHERE x IS NOT NULL] AS prs_cr
    }}
    CALL (enc, obs_nodes, proc_nodes) {{
      UNWIND ([enc] + obs_nodes + proc_nodes) AS pr_pf_src
      OPTIONAL MATCH (pr:Practitioner)-[r_pr_pf:PERFORMS]->(pr_pf_src)
      WHERE (r_pr_pf.Action IS NULL OR r_pr_pf.Action <> 'DELETE')
        AND {pr_filter}
      RETURN [x IN collect(DISTINCT pr) WHERE x IS NOT NULL] AS prs_pf
    }}
    CALL (fp_nodes, img_nodes, sr_nodes) {{
      UNWIND CASE WHEN size(fp_nodes) = 0 THEN [null] ELSE fp_nodes END AS fp_fb
      OPTIONAL MATCH (fp_fb)<-[r_sa:SAME_AS]-(pat:Patient)-[r_pg:BELONGS_TO]->(gp:Group)
      WHERE fp_fb IS NOT NULL
        AND (r_sa.Action IS NULL OR r_sa.Action <> 'DELETE')
        AND (pat.Action IS NULL OR pat.Action <> 'DELETE')
        AND (r_pg.Action IS NULL OR r_pg.Action <> 'DELETE')
        AND (gp.Action IS NULL OR gp.Action <> 'DELETE')
        AND coalesce(gp.is_active, true) = true
      WITH img_nodes, sr_nodes, [gid IN collect(DISTINCT gp.id) WHERE gid IS NOT NULL] AS pat_gids
      UNWIND CASE WHEN size(img_nodes) = 0 THEN [null] ELSE img_nodes END AS img_fb
      OPTIONAL MATCH (img_fb)-[r_rs:REFERENCES_STUDY]->(st1:Study)-[r_sg1:PERFORMED_AT]->(gs1:Group)
      WHERE img_fb IS NOT NULL
        AND (r_rs.Action IS NULL OR r_rs.Action <> 'DELETE')
        AND (st1.Action IS NULL OR st1.Action <> 'DELETE')
        AND (r_sg1.Action IS NULL OR r_sg1.Action <> 'DELETE')
        AND (gs1.Action IS NULL OR gs1.Action <> 'DELETE')
        AND coalesce(gs1.is_active, true) = true
      WITH sr_nodes, pat_gids, [gid IN collect(DISTINCT gs1.id) WHERE gid IS NOT NULL] AS img_gids
      UNWIND CASE WHEN size(sr_nodes) = 0 THEN [null] ELSE sr_nodes END AS sr_fb
      OPTIONAL MATCH (sr_fb)-[r_fb:FULFILLED_BY]->(st2:Study)-[r_sg2:PERFORMED_AT]->(gs2:Group)
      WHERE sr_fb IS NOT NULL
        AND (r_fb.Action IS NULL OR r_fb.Action <> 'DELETE')
        AND (st2.Action IS NULL OR st2.Action <> 'DELETE')
        AND (r_sg2.Action IS NULL OR r_sg2.Action <> 'DELETE')
        AND (gs2.Action IS NULL OR gs2.Action <> 'DELETE')
        AND coalesce(gs2.is_active, true) = true
      WITH pat_gids, img_gids, [gid IN collect(DISTINCT gs2.id) WHERE gid IS NOT NULL] AS sr_gids
      RETURN pat_gids + img_gids + sr_gids AS fallback_group_ids
    }}
    WITH enc, owning_group_ids, fallback_group_ids, patient_props, conditions_props,
         observations_props, procedures_props, imaging_studies_props,
         service_requests_props, diagnostic_reports_props, locations_props,
         (orgs_sp + orgs_po + orgs_req + orgs_cr + orgs_pf) AS all_orgs,
         (prs_req + prs_cr + prs_pf) AS all_prs
    RETURN properties(enc) AS encounter_props,
           owning_group_ids,
           fallback_group_ids,
           patient_props,
           conditions_props,
           observations_props,
           procedures_props,
           imaging_studies_props,
           service_requests_props,
           diagnostic_reports_props,
           locations_props,
           [o IN all_orgs | properties(o)] AS organizations_props,
           [pr IN all_prs | properties(pr)] AS practitioners_props
    """
    return query  # type: ignore[return-value]


def _build_locate_service_requests_cypher() -> LiteralString:
    """Build deterministic ServiceRequest (ImagingOrder) and ImagingStudy locator Cypher."""
    s_filter = _active_test_filter("s")
    se_filter = _active_test_filter("se")
    i_filter = _active_test_filter("i")
    pat_filter = _active_test_filter("pat")
    fp_filter = _active_test_filter("fp")
    sr_filter = _active_test_filter("sr")
    img_filter = _active_test_filter("img")
    enc_filter = _active_test_filter("enc")

    query = f"""
    CALL () {{
      OPTIONAL MATCH (s:Study)
      WHERE {s_filter}
        AND (
          ($study_instance_uid IS NOT NULL AND s.study_instance_uid = $study_instance_uid)
          OR ($accession_number IS NOT NULL AND s.accession_number IS NOT NULL
              AND trim(s.accession_number) = $accession_number)
        )
      RETURN [x IN collect(DISTINCT s) WHERE x IS NOT NULL] AS st_direct
    }}
    CALL () {{
      OPTIONAL MATCH (s:Study)-[r_hs:HAS_SERIES]->(se:Series)
      WHERE $series_instance_uid IS NOT NULL
        AND (r_hs.Action IS NULL OR r_hs.Action <> 'DELETE')
        AND {s_filter}
        AND {se_filter}
        AND se.series_instance_uid = $series_instance_uid
      RETURN [x IN collect(DISTINCT s) WHERE x IS NOT NULL] AS st_series
    }}
    CALL () {{
      OPTIONAL MATCH (s:Study)-[r_hs:HAS_SERIES]->(se:Series)-[r_hi:HAS_INSTANCE]->(i:Instance)
      WHERE $sop_instance_uid IS NOT NULL
        AND (r_hs.Action IS NULL OR r_hs.Action <> 'DELETE')
        AND (r_hi.Action IS NULL OR r_hi.Action <> 'DELETE')
        AND {s_filter}
        AND {se_filter}
        AND {i_filter}
        AND i.sop_instance_uid = $sop_instance_uid
      RETURN [x IN collect(DISTINCT s) WHERE x IS NOT NULL] AS st_inst
    }}
    CALL () {{
      OPTIONAL MATCH (pat:Patient)
      WHERE $patient_id IS NOT NULL
        AND {pat_filter}
        AND pat.patient_id = $patient_id
      WITH pat
      OPTIONAL MATCH (pat)-[r_pg:BELONGS_TO]->(gp:Group)
      WHERE pat IS NOT NULL
        AND (r_pg.Action IS NULL OR r_pg.Action <> 'DELETE')
        AND (gp.Action IS NULL OR gp.Action <> 'DELETE')
        AND coalesce(gp.is_active, true) = true
      WITH pat, [gid IN collect(DISTINCT gp.id) WHERE gid IS NOT NULL] AS pat_group_ids
      OPTIONAL MATCH (pat)-[r_p_hs:HAS_STUDY]->(s:Study)
      WHERE pat IS NOT NULL
        AND (r_p_hs.Action IS NULL OR r_p_hs.Action <> 'DELETE')
        AND {s_filter}
      WITH pat, pat_group_ids, [x IN collect(DISTINCT s) WHERE x IS NOT NULL] AS pat_studies
      WITH [x IN collect(CASE WHEN pat IS NOT NULL THEN {{
              id: pat.id,
              group_ids: pat_group_ids
           }} END) WHERE x IS NOT NULL] AS matched_patients,
           collect(pat_studies) AS pat_study_lists
      UNWIND CASE WHEN size(pat_study_lists) = 0 THEN [[]] ELSE pat_study_lists END AS psl
      UNWIND CASE WHEN size(psl) = 0 THEN [null] ELSE psl END AS ps
      RETURN matched_patients,
             [x IN collect(DISTINCT ps) WHERE x IS NOT NULL] AS st_pat
    }}
    CALL () {{
      OPTIONAL MATCH (fp:FHIR_Patient)
      WHERE $patient_id IS NOT NULL
        AND {fp_filter}
        AND (('|' + $patient_id) IN coalesce(fp.identifiers, []) OR fp.resource_id = $patient_id)
      RETURN [x IN collect(DISTINCT fp) WHERE x IS NOT NULL] AS matched_fps
    }}
    WITH matched_patients,
         matched_fps,
         st_direct + st_series + st_inst + st_pat AS raw_studies
    UNWIND CASE WHEN size(raw_studies) = 0 THEN [null] ELSE raw_studies END AS st_item
    WITH matched_patients, matched_fps, collect(DISTINCT st_item) AS studies_dedup
    WITH matched_patients, matched_fps, [x IN studies_dedup WHERE x IS NOT NULL] AS matched_studies
    CALL (matched_studies) {{
      UNWIND CASE WHEN size(matched_studies) = 0 THEN [null] ELSE matched_studies END AS ms
      CALL (ms) {{
        OPTIONAL MATCH (ms)-[r_sg:PERFORMED_AT]->(gs:Group)
        WHERE ms IS NOT NULL
          AND (r_sg.Action IS NULL OR r_sg.Action <> 'DELETE')
          AND (gs.Action IS NULL OR gs.Action <> 'DELETE')
          AND coalesce(gs.is_active, true) = true
        RETURN [gid IN collect(DISTINCT gs.id) WHERE gid IS NOT NULL] AS ms_study_group_ids
      }}
      CALL (ms) {{
        OPTIONAL MATCH (pat_ms:Patient)-[r_pms:HAS_STUDY]->(ms)
        WHERE ms IS NOT NULL
          AND (r_pms.Action IS NULL OR r_pms.Action <> 'DELETE')
          AND (pat_ms.Action IS NULL OR pat_ms.Action <> 'DELETE')
        OPTIONAL MATCH (pat_ms)-[r_pg:BELONGS_TO]->(gp:Group)
        WHERE pat_ms IS NOT NULL
          AND (r_pg.Action IS NULL OR r_pg.Action <> 'DELETE')
          AND (gp.Action IS NULL OR gp.Action <> 'DELETE')
          AND coalesce(gp.is_active, true) = true
        RETURN [gid IN collect(DISTINCT gp.id) WHERE gid IS NOT NULL] AS ms_patient_group_ids
      }}
      RETURN [x IN collect(CASE WHEN ms IS NOT NULL THEN {{
          id: ms.id,
          study_instance_uid: ms.study_instance_uid,
          accession_number: ms.accession_number,
          study_date: ms.study_date,
          study_description: ms.study_description,
          study_group_ids: ms_study_group_ids,
          patient_group_ids: ms_patient_group_ids
      }} END) WHERE x IS NOT NULL] AS matched_studies_out
    }}
    CALL (matched_studies) {{
      UNWIND CASE WHEN size(matched_studies) = 0 THEN [null] ELSE matched_studies END AS ms
      OPTIONAL MATCH (sr:ServiceRequest)-[r_fb:FULFILLED_BY]->(ms)
      WHERE ms IS NOT NULL
        AND (r_fb.Action IS NULL OR r_fb.Action <> 'DELETE')
        AND {sr_filter}
      RETURN [x IN collect(DISTINCT sr) WHERE x IS NOT NULL] AS sr_via_fb
    }}
    CALL () {{
      OPTIONAL MATCH (sr:ServiceRequest)
      WHERE $accession_number IS NOT NULL
        AND {sr_filter}
        AND ('|' + $accession_number) IN coalesce(sr.identifiers, [])
      RETURN [x IN collect(DISTINCT sr) WHERE x IS NOT NULL] AS sr_via_acc
    }}
    CALL (matched_studies) {{
      UNWIND CASE WHEN size(matched_studies) = 0 THEN [null] ELSE matched_studies END AS ms
      OPTIONAL MATCH (img:ImagingStudy)-[r_rs:REFERENCES_STUDY]->(ms)
      WHERE ms IS NOT NULL
        AND (r_rs.Action IS NULL OR r_rs.Action <> 'DELETE')
        AND {img_filter}
      RETURN [x IN collect(DISTINCT img) WHERE x IS NOT NULL] AS is_via_study
    }}
    CALL (matched_studies) {{
      UNWIND CASE WHEN size(matched_studies) = 0 THEN [null] ELSE matched_studies END AS ms
      OPTIONAL MATCH (ms)-[r_hs1:HAS_SERIES]->(se1:Series)<-[r_rse:REFERENCES_SERIES]-(img:ImagingStudy)
      WHERE ms IS NOT NULL
        AND (r_hs1.Action IS NULL OR r_hs1.Action <> 'DELETE')
        AND (r_rse.Action IS NULL OR r_rse.Action <> 'DELETE')
        AND (se1.Action IS NULL OR se1.Action <> 'DELETE')
        AND {img_filter}
      RETURN [x IN collect(DISTINCT img) WHERE x IS NOT NULL] AS is_via_series
    }}
    CALL (matched_studies) {{
      UNWIND CASE WHEN size(matched_studies) = 0 THEN [null] ELSE matched_studies END AS ms
      OPTIONAL MATCH (ms)-[r_hs2:HAS_SERIES]->(se2:Series)
                     -[r_hi2:HAS_INSTANCE]->(i2:Instance)
                     <-[r_ri:REFERENCES_INSTANCE]-(img:ImagingStudy)
      WHERE ms IS NOT NULL
        AND (r_hs2.Action IS NULL OR r_hs2.Action <> 'DELETE')
        AND (r_hi2.Action IS NULL OR r_hi2.Action <> 'DELETE')
        AND (r_ri.Action IS NULL OR r_ri.Action <> 'DELETE')
        AND (se2.Action IS NULL OR se2.Action <> 'DELETE')
        AND (i2.Action IS NULL OR i2.Action <> 'DELETE')
        AND {img_filter}
      RETURN [x IN collect(DISTINCT img) WHERE x IS NOT NULL] AS is_via_inst
    }}
    CALL (matched_fps) {{
      UNWIND CASE WHEN size(matched_fps) = 0 THEN [null] ELSE matched_fps END AS fp_m
      OPTIONAL MATCH (sr:ServiceRequest)-[r_s_fp:SUBJECT]->(fp_m)
      WHERE fp_m IS NOT NULL
        AND (r_s_fp.Action IS NULL OR r_s_fp.Action <> 'DELETE')
        AND {sr_filter}
      OPTIONAL MATCH (img:ImagingStudy)-[r_i_fp:SUBJECT]->(fp_m)
      WHERE fp_m IS NOT NULL
        AND (r_i_fp.Action IS NULL OR r_i_fp.Action <> 'DELETE')
        AND {img_filter}
      RETURN [x IN collect(DISTINCT sr) WHERE x IS NOT NULL] AS sr_via_pat,
             [x IN collect(DISTINCT img) WHERE x IS NOT NULL] AS is_via_pat
    }}
    WITH matched_patients,
         matched_studies_out,
         sr_via_fb,
         sr_via_acc,
         sr_via_pat,
         is_via_study,
         is_via_series,
         is_via_inst,
         is_via_pat,
         (CASE WHEN size(is_via_study) > 0 THEN is_via_study ELSE is_via_series + is_via_inst END) AS is_from_studies
    CALL (is_from_studies) {{
      UNWIND CASE WHEN size(is_from_studies) = 0 THEN [null] ELSE is_from_studies END AS img_b
      OPTIONAL MATCH (img_b)-[r_bo:BASED_ON]->(sr:ServiceRequest)
      WHERE img_b IS NOT NULL
        AND (r_bo.Action IS NULL OR r_bo.Action <> 'DELETE')
        AND {sr_filter}
      RETURN [x IN collect(DISTINCT sr) WHERE x IS NOT NULL] AS sr_via_based_on
    }}
    WITH matched_patients,
         matched_studies_out,
         [x IN sr_via_fb | {{node: x, path: 'FULFILLED_BY'}}]
         + [x IN sr_via_based_on | {{
             node: x,
             path: CASE
               WHEN size(is_via_study) > 0 THEN 'REFERENCES_STUDY->BASED_ON'
               WHEN size(is_via_series) > 0 THEN 'REFERENCES_SERIES->BASED_ON'
               ELSE 'REFERENCES_INSTANCE->BASED_ON'
             END
           }}]
         + [x IN sr_via_acc | {{node: x, path: 'ACCESSION_IDENTIFIER'}}]
         + [x IN sr_via_pat | {{node: x, path: 'PATIENT_SUBJECT'}}] AS sr_tagged,
         [x IN is_via_study | {{node: x, path: 'REFERENCES_STUDY'}}]
         + [x IN (CASE WHEN size(is_via_study) > 0 THEN [] ELSE is_via_series END)
            | {{node: x, path: 'REFERENCES_SERIES'}}]
         + [x IN (CASE WHEN size(is_via_study) > 0 THEN [] ELSE is_via_inst END)
            | {{node: x, path: 'REFERENCES_INSTANCE'}}]
         + [x IN is_via_pat | {{node: x, path: 'PATIENT_SUBJECT'}}] AS is_tagged
    CALL (sr_tagged) {{
      UNWIND CASE WHEN size(sr_tagged) = 0 THEN [null] ELSE sr_tagged END AS item
      WITH item.node AS sr, item.path AS link_path
      OPTIONAL MATCH (sr)-[r_enc:PERFORMED_IN]->(enc:Encounter)
      WHERE sr IS NOT NULL
        AND (r_enc.Action IS NULL OR r_enc.Action <> 'DELETE')
        AND {enc_filter}
      CALL (enc) {{
        OPTIONAL MATCH (enc)-[r_eg:BELONGS_TO]->(eg:Group)
        WHERE enc IS NOT NULL
          AND (r_eg.Action IS NULL OR r_eg.Action <> 'DELETE')
          AND (eg.Action IS NULL OR eg.Action <> 'DELETE')
          AND coalesce(eg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT eg.id) WHERE gid IS NOT NULL] AS enc_owning
      }}
      CALL (enc) {{
        OPTIONAL MATCH (enc)-[r_efp:SUBJECT]->(efp:FHIR_Patient)
                       <-[r_esa:SAME_AS]-(ep:Patient)-[r_epg:BELONGS_TO]->(epg:Group)
        WHERE enc IS NOT NULL
          AND (r_efp.Action IS NULL OR r_efp.Action <> 'DELETE')
          AND (efp.Action IS NULL OR efp.Action <> 'DELETE')
          AND (r_esa.Action IS NULL OR r_esa.Action <> 'DELETE')
          AND (ep.Action IS NULL OR ep.Action <> 'DELETE')
          AND (r_epg.Action IS NULL OR r_epg.Action <> 'DELETE')
          AND (epg.Action IS NULL OR epg.Action <> 'DELETE')
          AND coalesce(epg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT epg.id) WHERE gid IS NOT NULL] AS ep_gids
      }}
      CALL (sr) {{
        OPTIONAL MATCH (sr)-[r_sr_st:FULFILLED_BY]->(sr_st:Study)-[r_sr_sg:PERFORMED_AT]->(sr_sg:Group)
        WHERE sr IS NOT NULL
          AND (r_sr_st.Action IS NULL OR r_sr_st.Action <> 'DELETE')
          AND (sr_st.Action IS NULL OR sr_st.Action <> 'DELETE')
          AND (r_sr_sg.Action IS NULL OR r_sr_sg.Action <> 'DELETE')
          AND (sr_sg.Action IS NULL OR sr_sg.Action <> 'DELETE')
          AND coalesce(sr_sg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT sr_sg.id) WHERE gid IS NOT NULL] AS sr_s_gids
      }}
      CALL (sr) {{
        OPTIONAL MATCH (sr)-[r_sr_st2:FULFILLED_BY]->(sr_st2:Study)
                       <-[r_sr_hs:HAS_STUDY]-(sr_sp:Patient)-[r_sr_spg:BELONGS_TO]->(sr_spg:Group)
        WHERE sr IS NOT NULL
          AND (r_sr_st2.Action IS NULL OR r_sr_st2.Action <> 'DELETE')
          AND (sr_st2.Action IS NULL OR sr_st2.Action <> 'DELETE')
          AND (r_sr_hs.Action IS NULL OR r_sr_hs.Action <> 'DELETE')
          AND (sr_sp.Action IS NULL OR sr_sp.Action <> 'DELETE')
          AND (r_sr_spg.Action IS NULL OR r_sr_spg.Action <> 'DELETE')
          AND (sr_spg.Action IS NULL OR sr_spg.Action <> 'DELETE')
          AND coalesce(sr_spg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT sr_spg.id) WHERE gid IS NOT NULL] AS sr_st_pat_gids
      }}
      CALL (sr) {{
        OPTIONAL MATCH (sr)-[r_sfp:SUBJECT]->(sfp:FHIR_Patient)
                       <-[r_ssa:SAME_AS]-(sp:Patient)-[r_spg:BELONGS_TO]->(spg:Group)
        WHERE sr IS NOT NULL
          AND (r_sfp.Action IS NULL OR r_sfp.Action <> 'DELETE')
          AND (sfp.Action IS NULL OR sfp.Action <> 'DELETE')
          AND (r_ssa.Action IS NULL OR r_ssa.Action <> 'DELETE')
          AND (sp.Action IS NULL OR sp.Action <> 'DELETE')
          AND (r_spg.Action IS NULL OR r_spg.Action <> 'DELETE')
          AND (spg.Action IS NULL OR spg.Action <> 'DELETE')
          AND coalesce(spg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT spg.id) WHERE gid IS NOT NULL] AS sr_pat_gids
      }}
      RETURN [x IN collect(CASE WHEN sr IS NOT NULL THEN {{
          props: properties(sr),
          link_path: link_path,
          enc_props: properties(enc),
          enc_owning_group_ids: enc_owning,
          enc_fallback_group_ids: CASE
            WHEN size(sr_s_gids) > 0 THEN sr_s_gids
            ELSE ep_gids + sr_st_pat_gids + sr_pat_gids
          END,
          study_group_ids: sr_s_gids,
          patient_group_ids: ep_gids + sr_st_pat_gids + sr_pat_gids
      }} END) WHERE x IS NOT NULL] AS sr_hits
    }}
    CALL (is_tagged) {{
      UNWIND CASE WHEN size(is_tagged) = 0 THEN [null] ELSE is_tagged END AS item
      WITH item.node AS img, item.path AS link_path
      OPTIONAL MATCH (img)-[r_enc:PERFORMED_IN]->(enc:Encounter)
      WHERE img IS NOT NULL
        AND (r_enc.Action IS NULL OR r_enc.Action <> 'DELETE')
        AND {enc_filter}
      CALL (enc) {{
        OPTIONAL MATCH (enc)-[r_eg:BELONGS_TO]->(eg:Group)
        WHERE enc IS NOT NULL
          AND (r_eg.Action IS NULL OR r_eg.Action <> 'DELETE')
          AND (eg.Action IS NULL OR eg.Action <> 'DELETE')
          AND coalesce(eg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT eg.id) WHERE gid IS NOT NULL] AS enc_owning
      }}
      CALL (enc) {{
        OPTIONAL MATCH (enc)-[r_efp:SUBJECT]->(efp:FHIR_Patient)
                       <-[r_esa:SAME_AS]-(ep:Patient)-[r_epg:BELONGS_TO]->(epg:Group)
        WHERE enc IS NOT NULL
          AND (r_efp.Action IS NULL OR r_efp.Action <> 'DELETE')
          AND (efp.Action IS NULL OR efp.Action <> 'DELETE')
          AND (r_esa.Action IS NULL OR r_esa.Action <> 'DELETE')
          AND (ep.Action IS NULL OR ep.Action <> 'DELETE')
          AND (r_epg.Action IS NULL OR r_epg.Action <> 'DELETE')
          AND (epg.Action IS NULL OR epg.Action <> 'DELETE')
          AND coalesce(epg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT epg.id) WHERE gid IS NOT NULL] AS ep_gids
      }}
      CALL (img) {{
        OPTIONAL MATCH (img)-[r_is_st:REFERENCES_STUDY]->(st1:Study)
        WHERE img IS NOT NULL
          AND (r_is_st.Action IS NULL OR r_is_st.Action <> 'DELETE')
          AND (st1.Action IS NULL OR st1.Action <> 'DELETE')
        WITH img, [x IN collect(DISTINCT st1) WHERE x IS NOT NULL] AS st_direct
        OPTIONAL MATCH (img)-[r_is_se:REFERENCES_SERIES]->(se1:Series)<-[r_hs1:HAS_SERIES]-(st2:Study)
        WHERE img IS NOT NULL
          AND (r_is_se.Action IS NULL OR r_is_se.Action <> 'DELETE')
          AND (se1.Action IS NULL OR se1.Action <> 'DELETE')
          AND (r_hs1.Action IS NULL OR r_hs1.Action <> 'DELETE')
          AND (st2.Action IS NULL OR st2.Action <> 'DELETE')
        WITH img, st_direct, [x IN collect(DISTINCT st2) WHERE x IS NOT NULL] AS st_via_se
        OPTIONAL MATCH (img)-[r_is_in:REFERENCES_INSTANCE]->(i1:Instance)
                       <-[r_hi1:HAS_INSTANCE]-(se2:Series)<-[r_hs2:HAS_SERIES]-(st3:Study)
        WHERE img IS NOT NULL
          AND (r_is_in.Action IS NULL OR r_is_in.Action <> 'DELETE')
          AND (i1.Action IS NULL OR i1.Action <> 'DELETE')
          AND (r_hi1.Action IS NULL OR r_hi1.Action <> 'DELETE')
          AND (se2.Action IS NULL OR se2.Action <> 'DELETE')
          AND (r_hs2.Action IS NULL OR r_hs2.Action <> 'DELETE')
          AND (st3.Action IS NULL OR st3.Action <> 'DELETE')
        WITH st_direct, st_via_se, [x IN collect(DISTINCT st3) WHERE x IS NOT NULL] AS st_via_in
        WITH st_direct + st_via_se + st_via_in AS img_studies_raw
        UNWIND CASE WHEN size(img_studies_raw) = 0 THEN [null] ELSE img_studies_raw END AS img_st
        WITH collect(DISTINCT img_st) AS img_studies_dedup
        RETURN [x IN img_studies_dedup WHERE x IS NOT NULL] AS img_studies
      }}
      CALL (img_studies) {{
        UNWIND CASE WHEN size(img_studies) = 0 THEN [null] ELSE img_studies END AS ist
        OPTIONAL MATCH (ist)-[r_is_sg:PERFORMED_AT]->(is_sg:Group)
        WHERE ist IS NOT NULL
          AND (r_is_sg.Action IS NULL OR r_is_sg.Action <> 'DELETE')
          AND (is_sg.Action IS NULL OR is_sg.Action <> 'DELETE')
          AND coalesce(is_sg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT is_sg.id) WHERE gid IS NOT NULL] AS is_s_gids
      }}
      CALL (img_studies) {{
        UNWIND CASE WHEN size(img_studies) = 0 THEN [null] ELSE img_studies END AS ist
        OPTIONAL MATCH (ist)<-[r_is_hs:HAS_STUDY]-(is_sp:Patient)-[r_is_spg:BELONGS_TO]->(is_spg:Group)
        WHERE ist IS NOT NULL
          AND (r_is_hs.Action IS NULL OR r_is_hs.Action <> 'DELETE')
          AND (is_sp.Action IS NULL OR is_sp.Action <> 'DELETE')
          AND (r_is_spg.Action IS NULL OR r_is_spg.Action <> 'DELETE')
          AND (is_spg.Action IS NULL OR is_spg.Action <> 'DELETE')
          AND coalesce(is_spg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT is_spg.id) WHERE gid IS NOT NULL] AS is_st_pat_gids
      }}
      CALL (img) {{
        OPTIONAL MATCH (img)-[r_ifp:SUBJECT]->(ifp:FHIR_Patient)
                       <-[r_isa:SAME_AS]-(ip:Patient)-[r_ipg:BELONGS_TO]->(ipg:Group)
        WHERE img IS NOT NULL
          AND (r_ifp.Action IS NULL OR r_ifp.Action <> 'DELETE')
          AND (ifp.Action IS NULL OR ifp.Action <> 'DELETE')
          AND (r_isa.Action IS NULL OR r_isa.Action <> 'DELETE')
          AND (ip.Action IS NULL OR ip.Action <> 'DELETE')
          AND (r_ipg.Action IS NULL OR r_ipg.Action <> 'DELETE')
          AND (ipg.Action IS NULL OR ipg.Action <> 'DELETE')
          AND coalesce(ipg.is_active, true) = true
        RETURN [gid IN collect(DISTINCT ipg.id) WHERE gid IS NOT NULL] AS is_pat_gids
      }}
      RETURN [x IN collect(CASE WHEN img IS NOT NULL THEN {{
          props: properties(img),
          link_path: link_path,
          enc_props: properties(enc),
          enc_owning_group_ids: enc_owning,
          enc_fallback_group_ids: CASE
            WHEN size(is_s_gids) > 0 THEN is_s_gids
            ELSE ep_gids + is_st_pat_gids + is_pat_gids
          END,
          study_group_ids: is_s_gids,
          patient_group_ids: ep_gids + is_st_pat_gids + is_pat_gids
      }} END) WHERE x IS NOT NULL] AS is_hits
    }}
    RETURN matched_patients,
           matched_studies_out AS matched_studies,
           sr_hits,
           is_hits
    """
    return query  # type: ignore[return-value]


fhir_service = FhirService()
