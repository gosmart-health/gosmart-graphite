"""Pydantic v2 response models for Encounter clinical context and ServiceRequest locating."""

from __future__ import annotations

from enum import StrEnum
from typing import Dict, List, Optional

from pydantic import BaseModel, Field


class FHIRResourceContextType(StrEnum):
    """Supported resource types returned inside an EncounterClinicalContext."""

    PATIENT = "Patient"
    CONDITION = "Condition"
    OBSERVATION = "Observation"
    PROCEDURE = "Procedure"
    IMAGING_STUDY = "ImagingStudy"
    SERVICE_REQUEST = "ServiceRequest"
    DIAGNOSTIC_REPORT = "DiagnosticReport"
    LOCATION = "Location"
    ORGANIZATION = "Organization"
    PRACTITIONER = "Practitioner"


class FHIRResourceSummary(BaseModel):
    """Common identity and lifecycle metadata shared by all serialized FHIR node summaries."""

    id: str = Field(..., description="Neo4j deterministic UUIDv5 node id")
    resource_type: str = Field(..., description="FHIR R4B resource type (e.g. 'Patient', 'ServiceRequest')")
    resource_id: str = Field(..., description="Source FHIR server resource id")
    fhir_ref: str = Field(..., description="FHIR URI fragment '<ResourceType>/<resource_id>'")
    status: Optional[str] = Field(default=None, description="Resource lifecycle status")
    test_id: Optional[str] = Field(default=None, description="Optional test isolation identifier")
    resource_uri: Optional[str] = Field(
        default=None,
        description="External raw FHIR payload URI when stored outside Neo4j",
    )


class EncounterParticipantSummary(BaseModel):
    """Lightweight summary of an Encounter.participant entry."""

    types: List[str] = Field(default_factory=list)
    individual: Optional[str] = None
    period_start: Optional[str] = None
    period_end: Optional[str] = None


class CodedQuantitySummary(BaseModel):
    """Human-readable coded numeric measurement."""

    code: Optional[str] = None
    value: Optional[float] = None
    unit: Optional[str] = None


class ObservationComponentSummary(BaseModel):
    """Summary of an Observation.component entry (numeric, coded, or string)."""

    codes: List[str] = Field(default_factory=list)
    value_summary: Optional[str] = None
    numeric_value: Optional[float] = None
    unit: Optional[str] = None
    value_string: Optional[str] = None
    value_codeable_concept: List[str] = Field(default_factory=list)
    interpretations: List[str] = Field(default_factory=list)
    reference_ranges: List[str] = Field(default_factory=list)


class PatientSummary(FHIRResourceSummary):
    """Human-readable FHIR Patient summary."""

    resource_type: str = "Patient"
    name: List[str] = Field(default_factory=list)
    gender: Optional[str] = None
    birth_date: Optional[str] = None
    active: Optional[bool] = None
    identifiers: List[str] = Field(default_factory=list)
    managing_organization: Optional[str] = None
    deceased: Optional[str] = None


class EncounterSummary(FHIRResourceSummary):
    """Human-readable FHIR Encounter summary."""

    resource_type: str = "Encounter"
    class_code: Optional[str] = None
    types: List[str] = Field(default_factory=list)
    reason_codes: List[str] = Field(default_factory=list)
    subject: Optional[str] = None
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    participants: List[EncounterParticipantSummary] = Field(default_factory=list)
    locations: List[str] = Field(default_factory=list)
    service_provider: Optional[str] = None
    hospitalization_discharge_disposition: List[str] = Field(default_factory=list)


class ConditionSummary(FHIRResourceSummary):
    """Human-readable FHIR Condition summary."""

    resource_type: str = "Condition"
    clinical_status: List[str] = Field(default_factory=list)
    verification_status: List[str] = Field(default_factory=list)
    categories: List[str] = Field(default_factory=list)
    codes: List[str] = Field(default_factory=list)
    code_text: Optional[str] = None
    subject: Optional[str] = None
    encounter: Optional[str] = None
    onset_datetime: Optional[str] = None
    abatement_datetime: Optional[str] = None
    recorded_date: Optional[str] = None
    severity: List[str] = Field(default_factory=list)
    body_sites: List[str] = Field(default_factory=list)
    notes: List[str] = Field(default_factory=list)


class ObservationSummary(FHIRResourceSummary):
    """Human-readable FHIR Observation summary."""

    resource_type: str = "Observation"
    categories: List[str] = Field(default_factory=list)
    codes: List[str] = Field(default_factory=list)
    code_text: Optional[str] = None
    value_summary: Optional[str] = None
    value_string: Optional[str] = None
    value_codeable_concept: List[str] = Field(default_factory=list)
    numeric_values: List[CodedQuantitySummary] = Field(default_factory=list)
    components: List[ObservationComponentSummary] = Field(default_factory=list)
    body_sites: List[str] = Field(default_factory=list)
    interpretations: List[str] = Field(default_factory=list)
    reference_ranges: List[str] = Field(default_factory=list)
    effective_datetime: Optional[str] = None
    issued: Optional[str] = None
    subject: Optional[str] = None
    encounter: Optional[str] = None
    based_on: List[str] = Field(default_factory=list)
    performers: List[str] = Field(default_factory=list)
    notes: List[str] = Field(default_factory=list)


class ProcedureSummary(FHIRResourceSummary):
    """Human-readable FHIR Procedure summary."""

    resource_type: str = "Procedure"
    categories: List[str] = Field(default_factory=list)
    codes: List[str] = Field(default_factory=list)
    code_text: Optional[str] = None
    reason_codes: List[str] = Field(default_factory=list)
    reason_code_text: Optional[str] = None
    body_sites: List[str] = Field(default_factory=list)
    body_site_text: Optional[str] = None
    performed_datetime: Optional[str] = None
    performed_period_start: Optional[str] = None
    performed_period_end: Optional[str] = None
    outcome: List[str] = Field(default_factory=list)
    performers: List[str] = Field(default_factory=list)
    recorder: Optional[str] = None
    asserter: Optional[str] = None
    location: Optional[str] = None
    based_on: List[str] = Field(default_factory=list)
    part_of: List[str] = Field(default_factory=list)
    reports: List[str] = Field(default_factory=list)
    subject: Optional[str] = None
    encounter: Optional[str] = None
    notes: List[str] = Field(default_factory=list)


class ImagingStudySummary(FHIRResourceSummary):
    """Human-readable FHIR ImagingStudy summary."""

    resource_type: str = "ImagingStudy"
    study_uid: Optional[str] = None
    series_uids: List[str] = Field(default_factory=list)
    instance_uids: List[str] = Field(default_factory=list)
    identifiers: List[str] = Field(default_factory=list)
    started: Optional[str] = None
    description: Optional[str] = None
    procedure_codes: List[str] = Field(default_factory=list)
    procedure_code_text: Optional[str] = None
    modalities: List[str] = Field(default_factory=list)
    body_sites: List[str] = Field(default_factory=list)
    number_of_series: Optional[int] = None
    number_of_instances: Optional[int] = None
    location: Optional[str] = None
    based_on: List[str] = Field(default_factory=list)
    reason_codes: List[str] = Field(default_factory=list)
    series_started: List[str] = Field(default_factory=list)
    subject: Optional[str] = None
    encounter: Optional[str] = None


class ServiceRequestSummary(FHIRResourceSummary):
    """Human-readable FHIR ServiceRequest (ImagingOrder) summary."""

    resource_type: str = "ServiceRequest"
    intent: Optional[str] = None
    priority: Optional[str] = None
    identifiers: List[str] = Field(default_factory=list)
    categories: List[str] = Field(default_factory=list)
    codes: List[str] = Field(default_factory=list)
    code_text: Optional[str] = None
    reason_codes: List[str] = Field(default_factory=list)
    reason_code_text: Optional[str] = None
    body_sites: List[str] = Field(default_factory=list)
    body_site_text: Optional[str] = None
    occurrence_datetime: Optional[str] = None
    occurrence_period_start: Optional[str] = None
    occurrence_period_end: Optional[str] = None
    authored_on: Optional[str] = None
    requester: Optional[str] = None
    patient_instruction: Optional[str] = None
    supporting_info: List[str] = Field(default_factory=list)
    notes: List[str] = Field(default_factory=list)
    subject: Optional[str] = None
    encounter: Optional[str] = None


class DiagnosticReportAttachment(BaseModel):
    """Attachment descriptor for DiagnosticReport.presentedForm entries."""

    title: Optional[str] = None
    content_type: str = Field(..., description="Magic-byte detected MIME type (or declared type for url-only entries)")
    declared_content_type: Optional[str] = None
    is_binary: bool = False
    decoded: bool = False
    size_bytes: Optional[int] = None
    url: Optional[str] = None
    html_content: Optional[str] = Field(
        default=None,
        description=(
            "Server-sanitized HTML content returned only when detected content_type is 'text/html'. "
            "Clients must still treat this field as untrusted HTML (e.g. render inside a sandboxed "
            "iframe without allow-scripts or sanitize with DOMPurify before inserting into the DOM)."
        ),
    )
    note: Optional[str] = None


class DiagnosticReportSummary(FHIRResourceSummary):
    """Human-readable FHIR DiagnosticReport summary with binary-safe attachment handling."""

    resource_type: str = "DiagnosticReport"
    categories: List[str] = Field(default_factory=list)
    codes: List[str] = Field(default_factory=list)
    code_text: Optional[str] = None
    effective_datetime: Optional[str] = None
    issued: Optional[str] = None
    conclusion: Optional[str] = None
    conclusion_codes: List[str] = Field(default_factory=list)
    findings: Optional[str] = None
    narrative_text: Optional[str] = None
    attachments: List[DiagnosticReportAttachment] = Field(default_factory=list)
    has_binary_attachment: bool = False
    has_html_attachment: bool = False
    performers: List[str] = Field(default_factory=list)
    results: List[str] = Field(default_factory=list)
    based_on: List[str] = Field(default_factory=list)
    imaging_studies: List[str] = Field(default_factory=list)
    subject: Optional[str] = None
    encounter: Optional[str] = None


class LocationSummary(FHIRResourceSummary):
    """Human-readable FHIR Location summary."""

    resource_type: str = "Location"
    name: Optional[str] = None
    alias: List[str] = Field(default_factory=list)
    description: Optional[str] = None
    mode: Optional[str] = None
    operational_status: Optional[str] = None
    types: List[str] = Field(default_factory=list)
    physical_type: Optional[str] = None
    telecom: List[str] = Field(default_factory=list)
    address: Optional[str] = None
    managing_organization: Optional[str] = None
    part_of: Optional[str] = None


class OrganizationSummary(FHIRResourceSummary):
    """Human-readable FHIR Organization summary."""

    resource_type: str = "Organization"
    name: Optional[str] = None
    alias: List[str] = Field(default_factory=list)
    active: Optional[bool] = None
    types: List[str] = Field(default_factory=list)
    identifiers: List[str] = Field(default_factory=list)
    telecom: List[str] = Field(default_factory=list)
    address: List[str] = Field(default_factory=list)
    part_of: Optional[str] = None


class PractitionerSummary(FHIRResourceSummary):
    """Human-readable FHIR Practitioner summary."""

    resource_type: str = "Practitioner"
    name: List[str] = Field(default_factory=list)
    active: Optional[bool] = None
    gender: Optional[str] = None
    birth_date: Optional[str] = None
    identifiers: List[str] = Field(default_factory=list)
    telecom: List[str] = Field(default_factory=list)
    address: List[str] = Field(default_factory=list)
    qualification_codes: List[str] = Field(default_factory=list)
    qualification_issuers: List[str] = Field(default_factory=list)
    communication: List[str] = Field(default_factory=list)
    specialties: List[str] = Field(default_factory=list)
    organizations: List[str] = Field(default_factory=list)


class EncounterClinicalContext(BaseModel):
    """Aggregated Encounter-centered clinical context across direct FHIR relationships."""

    encounter: EncounterSummary
    patient: Optional[PatientSummary] = None
    conditions: List[ConditionSummary] = Field(default_factory=list)
    observations: List[ObservationSummary] = Field(default_factory=list)
    procedures: List[ProcedureSummary] = Field(default_factory=list)
    imaging_studies: List[ImagingStudySummary] = Field(default_factory=list)
    service_requests: List[ServiceRequestSummary] = Field(default_factory=list)
    diagnostic_reports: List[DiagnosticReportSummary] = Field(default_factory=list)
    locations: List[LocationSummary] = Field(default_factory=list)
    organizations: List[OrganizationSummary] = Field(default_factory=list)
    practitioners: List[PractitionerSummary] = Field(default_factory=list)
    counts: Dict[str, int] = Field(default_factory=dict)
    cache_hit: bool = False
    cached_at: Optional[str] = None


class MatchedStudyRef(BaseModel):
    """Lightweight reference to a matched DICOM :Study node."""

    id: str
    study_instance_uid: str
    accession_number: Optional[str] = None
    study_date: Optional[str] = None
    study_description: Optional[str] = None


class EncounterOrderGroup(BaseModel):
    """ServiceRequest and ImagingStudy resources encapsulated under an owning Encounter."""

    encounter: EncounterSummary
    service_requests: List[ServiceRequestSummary] = Field(default_factory=list)
    imaging_studies: List[ImagingStudySummary] = Field(default_factory=list)
    link_paths: List[str] = Field(default_factory=list)
    clinical_context: Optional[EncounterClinicalContext] = None


class ServiceRequestLocatorResult(BaseModel):
    """Result of locating ImagingOrders (ServiceRequests) and ImagingStudies for DICOM identifiers."""

    query: Dict[str, Optional[str]] = Field(default_factory=dict)
    matched_studies: List[MatchedStudyRef] = Field(default_factory=list)
    encounters: List[EncounterOrderGroup] = Field(default_factory=list)
    unlinked_service_requests: List[ServiceRequestSummary] = Field(default_factory=list)
    unlinked_imaging_studies: List[ImagingStudySummary] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
