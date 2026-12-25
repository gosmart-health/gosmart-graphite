"""Unit tests for Encounter clinical context aggregation, ServiceRequest locator, caching, REST API, and MCP."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError
from neo4j.time import DateTime as Neo4jDateTime

from gosmart_graphite.main import create_app
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.model.fhir import (
    format_codeable_concept_short,
    format_coding_macro_short,
    format_coding_short,
    shorten_code_system,
)
from gosmart_graphite.service.fhir_service import (
    _ENCOUNTER_CONTEXT_CACHE,
    FHIRBatchFetcher,
    FhirService,
    ServiceRequestNotFoundError,
    fhir_service,
    invalidate_encounter_context_cache,
)
from gosmart_graphite.service.group_service import group_service
from gosmart_graphite.service.mcp_service import _current_mcp_user, mcp


@pytest.fixture(autouse=True)
def _clean_context_cache():
    invalidate_encounter_context_cache()
    yield
    invalidate_encounter_context_cache()


def _sample_encounter_row(
    *,
    owning_groups: list[str] | None = None,
    fallback_groups: list[str] | None = None,
) -> dict:
    plain_report_b64 = base64.b64encode(
        b"FINDINGS:\nNo acute pulmonary embolism.\nIMPRESSION:\nNormal CT chest.\n"
    ).decode("ascii")
    html_report_b64 = base64.b64encode(b"<!DOCTYPE html><html><body><h1>Radiology Report</h1></body></html>").decode(
        "ascii"
    )
    pdf_report_b64 = base64.b64encode(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\nbinary-pdf-content").decode("ascii")
    xml_report_b64 = base64.b64encode(b"<?xml version='1.0'?><doc><x>1</x></doc>").decode("ascii")
    ts = Neo4jDateTime(2026, 10, 30, 9, 30, 0, 0)

    return {
        "encounter_props": {
            "id": "enc-uuid-1",
            "resource_id": "enc-101",
            "status": "finished",
            "class": "http://terminology.hl7.org/CodeSystem/v3-ActCode|AMB|ambulatory",
            "type": ["http://snomed.info/sct|185349003|Encounter for check up"],
            "subject": "Patient/pat-101|Jane Doe",
            "periodStart": ts,
            "periodEnd": datetime(2026, 10, 30, 10, 15, tzinfo=timezone.utc),
            "location": ["Location/loc-1|Radiology Suite"],
            "serviceProvider": "Organization/org-1|Acme Hospital",
            "resource": json.dumps(
                {
                    "resourceType": "Encounter",
                    "id": "enc-101",
                    "reasonCode": [
                        {
                            "coding": [
                                {
                                    "system": "http://hl7.org/fhir/sid/icd-10-cm",
                                    "code": "R91.1",
                                    "display": "Solitary pulmonary nodule",
                                }
                            ]
                        }
                    ],
                }
            ),
        },
        "owning_group_ids": ["grp-a"] if owning_groups is None else owning_groups,
        "fallback_group_ids": ["grp-fb"] if fallback_groups is None else fallback_groups,
        "patient_props": {
            "id": "pat-uuid-1",
            "resource_id": "pat-101",
            "status": "active",
            "name": ["Jane Doe"],
            "gender": "female",
            "birthDate": "1980-05-15",
            "active": True,
            "identifiers": ["http://hospital.org/mrn|MRN-101", "|MRN-101", "http://hospital.org/mrn|"],
            "managingOrganization": "Organization/org-1|Acme Hospital",
            "resource": json.dumps({"resourceType": "Patient", "id": "pat-101", "deceasedBoolean": False}),
        },
        "conditions_props": [
            {
                "id": "cond-uuid-1",
                "resource_id": "cond-101",
                "status": "active",
                "clinicalStatus": ["http://terminology.hl7.org/CodeSystem/condition-clinical|active|Active"],
                "verificationStatus": ["http://terminology.hl7.org/CodeSystem/condition-ver-status|confirmed"],
                "category": ["http://terminology.hl7.org/CodeSystem/condition-category|encounter-diagnosis"],
                "code": ["http://hl7.org/fhir/sid/icd-10-cm|R91.1|Solitary pulmonary nodule"],
                "subject": "Patient/pat-101",
                "encounter": "Encounter/enc-101",
                "onsetDateTime": ts,
                "resource": json.dumps(
                    {
                        "resourceType": "Condition",
                        "id": "cond-101",
                        "code": {
                            "text": "Pulmonary nodule on screening",
                            "coding": [
                                {
                                    "system": "http://hl7.org/fhir/sid/icd-10-cm",
                                    "code": "R91.1",
                                    "display": "Solitary pulmonary nodule",
                                }
                            ],
                        },
                        "severity": {
                            "coding": [{"system": "http://snomed.info/sct", "code": "6736007", "display": "Moderate"}]
                        },
                        "note": [{"text": "Follow-up in 6 months"}],
                    }
                ),
            }
        ],
        "observations_props": [
            {
                "id": "obs-uuid-1",
                "resource_id": "obs-101",
                "status": "final",
                "code": ["http://loinc.org|2160-0|Creatinine"],
                "codes": ["http://loinc.org|2160-0|Creatinine"],
                "numericValues": [1.1],
                "units": ["http://unitsofmeasure.org|mg/dL|mg/dL"],
                "text": "Elevated baseline note",
                "subject": "Patient/pat-101",
                "encounter": "Encounter/enc-101",
                "resource": json.dumps(
                    {
                        "resourceType": "Observation",
                        "id": "obs-101",
                        "code": {
                            "text": "Serum Creatinine",
                            "coding": [{"system": "http://loinc.org", "code": "2160-0", "display": "Creatinine"}],
                        },
                        "effectiveDateTime": "2026-10-29T08:00:00Z",
                        "valueString": "1.1 mg/dL (normal)",
                        "valueCodeableConcept": {
                            "coding": [{"system": "http://snomed.info/sct", "code": "17621005", "display": "Normal"}]
                        },
                        "interpretation": [
                            {
                                "coding": [
                                    {
                                        "system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation",
                                        "code": "N",
                                        "display": "Normal",
                                    }
                                ]
                            }
                        ],
                        "referenceRange": [
                            {"low": {"value": 0.6, "unit": "mg/dL"}, "high": {"value": 1.3, "unit": "mg/dL"}}
                        ],
                        "component": [
                            {
                                "code": {
                                    "coding": [{"system": "http://loinc.org", "code": "8480-6", "display": "SBP"}]
                                },
                                "valueQuantity": {"value": 120, "unit": "mmHg"},
                            },
                            {
                                "code": {"text": "Posture"},
                                "valueString": "Sitting",
                            },
                        ],
                    }
                ),
            }
        ],
        "procedures_props": [
            {
                "id": "proc-uuid-1",
                "resource_id": "proc-101",
                "status": "completed",
                "code": ["http://www.ama-assn.org/go/cpt|71260|CT thorax with contrast"],
                "subject": "Patient/pat-101",
                "encounter": "Encounter/enc-101",
                "performedDateTime": ts,
                "resource": json.dumps(
                    {
                        "resourceType": "Procedure",
                        "id": "proc-101",
                        "code": {
                            "text": "Chest CT procedure",
                            "coding": [
                                {
                                    "system": "http://www.ama-assn.org/go/cpt",
                                    "code": "71260",
                                    "display": "CT thorax with contrast",
                                }
                            ],
                        },
                        "reasonCode": [{"text": "Nodule evaluation"}],
                        "bodySite": [{"text": "Thorax"}],
                    }
                ),
            }
        ],
        "imaging_studies_props": [
            {
                "id": "img-uuid-1",
                "resource_id": "img-101",
                "status": "available",
                "studyUid": "1.2.840.10008.1",
                "seriesUid": ["1.2.840.10008.1.1"],
                "instanceUid": ["1.2.840.10008.1.1.1"],
                "seriesModality": ["http://dicom.nema.org/resources/ontology/DCM|CT|CT"],
                "procedureCode": ["http://loinc.org|24627-2|CT Chest W contrast IV"],
                "procedureCodeText": "CT Chest W contrast IV",
                "started": ts,
                "seriesStarted": [ts],
                "subject": "Patient/pat-101",
                "encounter": "Encounter/enc-101",
                "basedOn": ["ServiceRequest/sr-101"],
                "resource": json.dumps(
                    {
                        "resourceType": "ImagingStudy",
                        "id": "img-101",
                        "description": "High-resolution contrast chest CT",
                    }
                ),
            }
        ],
        "service_requests_props": [
            {
                "id": "sr-uuid-1",
                "resource_id": "sr-101",
                "status": "active",
                "intent": "order",
                "priority": "stat",
                "identifiers": ["http://hosp.org/acc|ACC-101", "|ACC-101"],
                "code": ["http://loinc.org|24627-2|CT Chest W contrast IV"],
                "codeText": "CT Chest with IV Contrast",
                "requester": "Practitioner/pr-101|Dr. Lin",
                "subject": "Patient/pat-101",
                "encounter": "Encounter/enc-101",
                "authoredOn": ts,
                "resource": json.dumps(
                    {
                        "resourceType": "ServiceRequest",
                        "id": "sr-101",
                        "reasonCode": [
                            {
                                "text": "Nodule follow-up",
                                "coding": [
                                    {
                                        "system": "http://hl7.org/fhir/sid/icd-10-cm",
                                        "code": "R91.1",
                                        "display": "Solitary pulmonary nodule",
                                    }
                                ],
                            }
                        ],
                    }
                ),
            }
        ],
        "diagnostic_reports_props": [
            {
                "id": "dr-uuid-1",
                "resource_id": "dr-101",
                "status": "final",
                "code": ["http://loinc.org|24627-2|CT Chest W contrast IV"],
                "subject": "Patient/pat-101",
                "encounter": "Encounter/enc-101",
                "effectiveDateTime": ts,
                "issued": ts,
                "textDiv": "<div><h3>Summary</h3><p>Stable nodule.</p></div>",
                "presentedFormData": [plain_report_b64, html_report_b64, pdf_report_b64, xml_report_b64],
                "resource": json.dumps(
                    {
                        "resourceType": "DiagnosticReport",
                        "id": "dr-101",
                        "conclusionCode": [
                            {
                                "coding": [
                                    {
                                        "system": "http://snomed.info/sct",
                                        "code": "309529002",
                                        "display": "Mass of lung",
                                    }
                                ]
                            }
                        ],
                        "presentedForm": [
                            {"contentType": "text/plain", "title": "Narrative", "data": plain_report_b64},
                            {"contentType": "text/html", "title": "Web Report", "data": html_report_b64},
                            {"contentType": "application/pdf", "title": "Signed PDF", "data": pdf_report_b64},
                            {"contentType": "application/xml", "title": "CDA XML", "data": xml_report_b64},
                            {"contentType": "application/pdf", "title": "External PDF", "url": "Binary/pdf-ext"},
                        ],
                    }
                ),
            }
        ],
        "locations_props": [
            {"id": "loc-uuid-1", "resource_id": "loc-1", "name": "Radiology Suite", "status": "active"}
        ],
        "organizations_props": [{"id": "org-uuid-1", "resource_id": "org-1", "name": "Acme Hospital", "active": True}],
        "practitioners_props": [
            {
                "id": "pr-uuid-1",
                "resource_id": "pr-101",
                "name": ["Dr. Sarah Lin, MD"],
                "active": True,
                "qualificationCode": ["http://snomed.info/sct|309343006|Physician"],
            }
        ],
    }


def test_short_coding_formatting_no_urls():
    assert shorten_code_system("http://loinc.org") == "LOINC"
    assert shorten_code_system("http://snomed.info/sct") == "SNOMED"
    assert shorten_code_system("http://hl7.org/fhir/sid/icd-10-cm") == "ICD-10-CM"
    assert shorten_code_system("http://www.ama-assn.org/go/cpt") == "CPT"
    assert "http://" not in shorten_code_system("https://example.org/fhir/custom-codes")
    assert shorten_code_system("https://example.org/fhir/custom-codes") == "CUSTOM-CODES"

    assert (
        format_coding_short("http://loinc.org", "24627-2", "CT Chest W contrast IV")
        == "CT Chest W contrast IV (LOINC:24627-2)"
    )
    assert format_coding_short("http://loinc.org", "24627-2") == "(LOINC:24627-2)"
    assert (
        format_coding_macro_short("http://snomed.info/sct|51185008|Thoracic structure")
        == "Thoracic structure (SNOMED:51185008)"
    )

    cc = {
        "text": "CT Chest with IV Contrast",
        "coding": [
            {"system": "http://loinc.org", "code": "24627-2", "display": "CT Chest W contrast IV"},
            {"system": "http://www.ama-assn.org/go/cpt", "code": "71260", "display": "CT thorax w/ contrast"},
        ],
    }
    assert format_codeable_concept_short(cc) == [
        "CT Chest with IV Contrast (LOINC:24627-2)",
        "CT thorax w/ contrast (CPT:71260)",
    ]


@pytest.mark.anyio
async def test_encounter_context_projection_html_and_binary_attachments():
    client = MagicMock()
    client.execute_query = AsyncMock(return_value=[_sample_encounter_row()])
    svc = FhirService(client=client)

    with (
        patch("gosmart_graphite.service.fhir_service.record_audit") as mock_audit,
        patch("gosmart_graphite.service.fhir_service.logger") as mock_logger,
    ):
        ctx = await svc.get_encounter_clinical_context("enc-uuid-1", accessible_group_ids=["grp-a"])

    assert ctx is not None
    assert ctx.cache_hit is False
    assert ctx.encounter.id == "enc-uuid-1"
    assert ctx.encounter.fhir_ref == "Encounter/enc-101"
    assert ctx.encounter.period_start == "2026-10-30T09:30:00.000000000"
    assert ctx.patient is not None
    assert ctx.patient.fhir_ref == "Patient/pat-101"
    assert ctx.patient.resource_type == "Patient"
    assert ctx.conditions[0].code_text == "Pulmonary nodule on screening"
    assert "http://" not in ctx.conditions[0].codes[0]
    assert ctx.observations[0].code_text == "Serum Creatinine"
    assert ctx.observations[0].value_string == "1.1 mg/dL (normal)"
    assert ctx.observations[0].effective_datetime == "2026-10-29T08:00:00Z"
    assert ctx.observations[0].reference_ranges == ["0.6-1.3 mg/dL"]
    assert len(ctx.observations[0].components) == 2
    assert ctx.procedures[0].code_text == "Chest CT procedure"
    assert ctx.procedures[0].reason_code_text == "Nodule evaluation"
    assert ctx.imaging_studies[0].description == "High-resolution contrast chest CT"
    assert ctx.service_requests[0].reason_code_text == "Nodule follow-up"
    assert len(ctx.locations) == 1
    assert len(ctx.organizations) == 1
    assert len(ctx.practitioners) == 1

    dr = ctx.diagnostic_reports[0]
    assert dr.findings == "No acute pulmonary embolism."
    assert dr.conclusion == "Normal CT chest."
    assert dr.conclusion_codes == ["Mass of lung (SNOMED:309529002)"]
    assert dr.narrative_text == "Summary\nStable nodule."
    assert dr.has_html_attachment is True
    assert dr.has_binary_attachment is True

    by_title = {att.title: att for att in dr.attachments}
    assert by_title["Narrative"].decoded is True
    assert by_title["Narrative"].content_type == "text/plain"
    assert by_title["Web Report"].decoded is True
    assert by_title["Web Report"].content_type == "text/html"
    assert "<h1>Radiology Report</h1>" in (by_title["Web Report"].html_content or "")
    assert by_title["Signed PDF"].decoded is False
    assert by_title["Signed PDF"].is_binary is True
    assert by_title["Signed PDF"].content_type == "application/pdf"
    assert by_title["Signed PDF"].html_content is None
    assert (by_title["Signed PDF"].size_bytes or 0) > 0
    assert by_title["CDA XML"].decoded is False
    assert by_title["CDA XML"].content_type == "application/xml"
    assert by_title["External PDF"].url == "Binary/pdf-ext"
    assert by_title["External PDF"].decoded is False

    # Ensure raw resource JSON / base64 payloads never leak into serialized output
    dumped = json.dumps(ctx.model_dump(mode="json"))
    assert "binary-pdf-content" not in dumped
    assert "presentedFormData" not in dumped
    assert "textDiv" not in dumped

    # Miss logged
    mock_audit.assert_called_once()
    assert mock_audit.call_args.kwargs["action"] == AuditAction.FHIR_ENCOUNTER_CONTEXT_ACCESSED
    assert mock_audit.call_args.kwargs["details"]["cache_hit"] is False
    mock_logger.info.assert_called_once()


@pytest.mark.anyio
async def test_encounter_context_cache_hit_audits_and_enforces_rebac():
    client = MagicMock()
    client.execute_query = AsyncMock(return_value=[_sample_encounter_row(owning_groups=["grp-a"])])
    svc = FhirService(client=client)

    # Warm cache (miss)
    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        first = await svc.get_encounter_clinical_context("enc-uuid-1", accessible_group_ids=["grp-a"])
    assert first is not None and first.cache_hit is False
    assert client.execute_query.await_count == 1

    # Cache hit sliced to Condition: NO Neo4j call, YES audit (cache_hit=True), NO info log
    with (
        patch("gosmart_graphite.service.fhir_service.record_audit") as mock_audit,
        patch("gosmart_graphite.service.fhir_service.logger") as mock_logger,
    ):
        second = await svc.get_encounter_clinical_context(
            "enc-uuid-1",
            resource_types=["Condition"],
            accessible_group_ids=["grp-a"],
        )
    assert second is not None
    assert second.cache_hit is True
    assert client.execute_query.await_count == 1
    assert len(second.conditions) == 1
    assert second.observations == []
    assert second.diagnostic_reports == []
    mock_audit.assert_called_once()
    assert mock_audit.call_args.kwargs["action"] == AuditAction.FHIR_ENCOUNTER_CONTEXT_ACCESSED
    assert mock_audit.call_args.kwargs["status_code"] == 200
    assert mock_audit.call_args.kwargs["details"]["cache_hit"] is True
    assert mock_audit.call_args.kwargs["details"]["resource_types"] == ["Condition"]
    mock_logger.info.assert_not_called()

    # Unauthorized group must be denied even on warm cache and emit 403 audit
    with (
        patch("gosmart_graphite.service.fhir_service.record_audit") as mock_audit_denied,
        patch("gosmart_graphite.service.fhir_service.logger") as mock_logger_denied,
    ):
        denied = await svc.get_encounter_clinical_context("enc-uuid-1", accessible_group_ids=["grp-other"])
    assert denied is None
    assert client.execute_query.await_count == 1
    mock_audit_denied.assert_called_once()
    assert mock_audit_denied.call_args.kwargs["action"] == AuditAction.FHIR_ENCOUNTER_CONTEXT_ACCESSED
    assert mock_audit_denied.call_args.kwargs["status_code"] == 403
    assert mock_audit_denied.call_args.kwargs["severity"] == "WARNING"
    assert mock_audit_denied.call_args.kwargs["details"]["cache_hit"] is True
    assert mock_audit_denied.call_args.kwargs["details"]["authorized"] is False
    mock_logger_denied.info.assert_not_called()

    # Explicit invalidation forces reload
    svc.invalidate_encounter_cache(["enc-uuid-1"])
    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        third = await svc.get_encounter_clinical_context("enc-uuid-1", accessible_group_ids=["grp-a"])
    assert third is not None and third.cache_hit is False
    assert client.execute_query.await_count == 2


@pytest.mark.anyio
async def test_encounter_context_rebac_fallback_when_unlinked():
    client = MagicMock()
    client.execute_query = AsyncMock(
        return_value=[_sample_encounter_row(owning_groups=[], fallback_groups=["grp-study"])]
    )
    svc = FhirService(client=client)

    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        assert await svc.get_encounter_clinical_context("enc-uuid-1", accessible_group_ids=["grp-study"]) is not None
        assert await svc.get_encounter_clinical_context("enc-uuid-1", accessible_group_ids=["grp-other"]) is None


@pytest.mark.anyio
async def test_encounter_context_cache_lru_and_ttl(monkeypatch):
    monkeypatch.setenv("GOSMART_GS_FHIR_CONTEXT_CACHE_MAX_SIZE", "1")
    monkeypatch.setenv("GOSMART_GS_FHIR_CONTEXT_CACHE_TTL_SEC", "60")
    from gosmart_graphite.core.config import get_settings

    get_settings.cache_clear()
    try:
        row1 = _sample_encounter_row()
        row2 = _sample_encounter_row()
        row2["encounter_props"]["id"] = "enc-uuid-2"
        row2["encounter_props"]["resource_id"] = "enc-202"

        client = MagicMock()
        client.execute_query = AsyncMock(side_effect=[[row1], [row2]])
        svc = FhirService(client=client)

        with patch("gosmart_graphite.service.fhir_service.record_audit"):
            await svc.get_encounter_clinical_context("enc-uuid-1")
            await svc.get_encounter_clinical_context("enc-uuid-2")
        # max_size=1 evicted enc-uuid-1
        assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-1", False, ""), ttl_sec=60) is None
        assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-2", False, ""), ttl_sec=60) is not None
        # TTL expired check
        assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-2", False, ""), ttl_sec=0) is None
    finally:
        get_settings.cache_clear()


@pytest.mark.anyio
async def test_locate_service_requests_multi_encounter_and_warnings():
    row = _sample_encounter_row()
    enc2_props = dict(row["encounter_props"], id="enc-uuid-2", resource_id="enc-202")
    sr1 = row["service_requests_props"][0]
    sr2 = dict(sr1, id="sr-uuid-2", resource_id="sr-202")
    client = MagicMock()
    client.execute_query = AsyncMock(
        return_value=[
            {
                "matched_patients": [{"id": "pat-1", "group_ids": ["grp-a"]}],
                "matched_studies": [
                    {
                        "id": "st-1",
                        "study_instance_uid": "1.2.840.10008.1",
                        "accession_number": "ACC-101",
                        "study_date": "20261030",
                        "study_description": "CT Chest",
                        "study_group_ids": ["grp-a"],
                        "patient_group_ids": ["grp-a"],
                    }
                ],
                "sr_hits": [
                    {
                        "props": sr1,
                        "link_path": "FULFILLED_BY",
                        "enc_props": row["encounter_props"],
                        "enc_owning_group_ids": ["grp-a"],
                        "enc_fallback_group_ids": [],
                        "study_group_ids": ["grp-a"],
                        "patient_group_ids": ["grp-a"],
                    },
                    {
                        "props": sr2,
                        "link_path": "PATIENT_SUBJECT",
                        "enc_props": enc2_props,
                        "enc_owning_group_ids": ["grp-a"],
                        "enc_fallback_group_ids": [],
                        "study_group_ids": ["grp-a"],
                        "patient_group_ids": ["grp-a"],
                    },
                ],
                "is_hits": [],
            }
        ]
    )
    svc = FhirService(client=client)

    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        res = await svc.locate_service_requests(patient_id="MRN-101", accessible_group_ids=["grp-a"])

    assert len(res.encounters) == 2
    assert res.encounters[0].encounter.fhir_ref == "Encounter/enc-101"
    assert res.encounters[1].encounter.fhir_ref == "Encounter/enc-202"
    assert res.encounters[0].service_requests[0].fhir_ref == "ServiceRequest/sr-101"
    assert res.encounters[0].link_paths == ["FULFILLED_BY"]
    assert len(res.warnings) == 1
    assert "ImagingStudy" in res.warnings[0]


@pytest.mark.anyio
async def test_locate_service_requests_not_found_hard_error():
    client = MagicMock()
    client.execute_query = AsyncMock(
        return_value=[
            {
                "matched_dicom_patient_exists": False,
                "matched_studies": [{"id": "st-1", "study_instance_uid": "1.2.3"}],
                "sr_hits": [],
                "is_hits": [],
            }
        ]
    )
    svc = FhirService(client=client)
    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        with pytest.raises(ServiceRequestNotFoundError, match="initiate a FHIR ingestion request"):
            await svc.locate_service_requests(study_instance_uid="1.2.3")


@pytest.mark.anyio
async def test_locate_service_requests_cross_tenant_isolation():
    row = _sample_encounter_row()
    sr_a = dict(row["service_requests_props"][0], id="sr-a", resource_id="sr-a")
    sr_b_unlinked = dict(sr_a, id="sr-b-unlinked", resource_id="sr-b-unlinked")
    sr_unowned = dict(sr_a, id="sr-unowned", resource_id="sr-unowned")
    is_b_unlinked = dict(row["imaging_studies_props"][0], id="is-b-unlinked", resource_id="is-b-unlinked")

    locator_row = {
        "matched_patients": [
            {"id": "pat-a", "group_ids": ["grp-a"]},
            {"id": "pat-b", "group_ids": ["grp-b"]},
        ],
        "matched_studies": [
            {
                "id": "st-a",
                "study_instance_uid": "1.2.840.10008.1",
                "accession_number": "ACC-SHARED",
                "study_group_ids": ["grp-a"],
                "patient_group_ids": ["grp-a"],
            },
            {
                "id": "st-b",
                "study_instance_uid": "1.2.840.10008.2",
                "accession_number": "ACC-SHARED",
                "study_group_ids": ["grp-b"],
                "patient_group_ids": ["grp-b"],
            },
        ],
        "sr_hits": [
            {
                "props": sr_a,
                "link_path": "PATIENT_SUBJECT",
                "enc_props": None,
                "enc_owning_group_ids": [],
                "enc_fallback_group_ids": [],
                "study_group_ids": [],
                "patient_group_ids": ["grp-a"],
            },
            {
                "props": sr_b_unlinked,
                "link_path": "FULFILLED_BY",
                "enc_props": None,
                "enc_owning_group_ids": [],
                "enc_fallback_group_ids": [],
                "study_group_ids": ["grp-b"],
                "patient_group_ids": ["grp-a"],
            },
            {
                "props": sr_unowned,
                "link_path": "ACCESSION_IDENTIFIER",
                "enc_props": None,
                "enc_owning_group_ids": [],
                "enc_fallback_group_ids": [],
                "study_group_ids": [],
                "patient_group_ids": [],
            },
        ],
        "is_hits": [
            {
                "props": is_b_unlinked,
                "link_path": "REFERENCES_STUDY",
                "enc_props": None,
                "enc_owning_group_ids": [],
                "enc_fallback_group_ids": [],
                "study_group_ids": ["grp-b"],
                "patient_group_ids": [],
            },
        ],
    }

    client = MagicMock()
    client.execute_query = AsyncMock(return_value=[locator_row])
    svc = FhirService(client=client)

    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        res_a = await svc.locate_service_requests(accession_number="ACC-SHARED", accessible_group_ids=["grp-a"])
    assert [s.id for s in res_a.matched_studies] == ["st-a"]
    assert [s.id for s in res_a.unlinked_service_requests] == ["sr-a"]
    assert res_a.unlinked_imaging_studies == []

    # Empty accessible groups must deny everything without leaking existence
    with patch("gosmart_graphite.service.fhir_service.record_audit") as mock_audit_empty:
        with pytest.raises(ServiceRequestNotFoundError, match="No DICOM study/patient"):
            await svc.locate_service_requests(accession_number="ACC-SHARED", accessible_group_ids=[])
    assert mock_audit_empty.call_args.kwargs["details"]["dicom_exists"] is False

    # Cross-tenant patient existence must not leak to another tenant on 404
    patient_only_row = {
        "matched_patients": [{"id": "pat-b", "group_ids": ["grp-b"]}],
        "matched_studies": [],
        "sr_hits": [],
        "is_hits": [],
    }
    client.execute_query = AsyncMock(return_value=[patient_only_row])
    with patch("gosmart_graphite.service.fhir_service.record_audit") as mock_audit_pat:
        with pytest.raises(ServiceRequestNotFoundError, match="No DICOM study/patient"):
            await svc.locate_service_requests(patient_id="MRN-B", accessible_group_ids=["grp-c"])
    assert mock_audit_pat.call_args.kwargs["details"]["dicom_exists"] is False

    # Admin (accessible_group_ids=None) sees both studies and unowned records
    client.execute_query = AsyncMock(return_value=[locator_row])
    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        res_admin = await svc.locate_service_requests(accession_number="ACC-SHARED", accessible_group_ids=None)
    assert {s.id for s in res_admin.matched_studies} == {"st-a", "st-b"}
    assert {s.id for s in res_admin.unlinked_service_requests} == {"sr-a", "sr-b-unlinked", "sr-unowned"}


@pytest.mark.anyio
async def test_upsert_and_link_invalidate_encounter_cache():
    from fhir.resources.R4B.condition import Condition

    from gosmart_graphite.service.fhir_service import EncRelevantResources

    row1 = _sample_encounter_row()
    row2 = _sample_encounter_row()
    row2["encounter_props"]["id"] = "enc-uuid-2"
    row2["encounter_props"]["resource_id"] = "enc-202"

    client = MagicMock()
    client.execute_query = AsyncMock(side_effect=[[row1], [row2]])
    graph_mock = MagicMock()
    graph_mock.init_schema_constraints = AsyncMock()
    svc = FhirService(client=client, graph_svc=graph_mock)

    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        await svc.get_encounter_clinical_context("enc-uuid-1")
        await svc.get_encounter_clinical_context("enc-uuid-2")
    assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-1", False, ""), ttl_sec=300) is not None
    assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-2", False, ""), ttl_sec=300) is not None

    cond_bundle = EncRelevantResources(
        conditions=[
            Condition.model_validate(
                {
                    "resourceType": "Condition",
                    "id": "cond-cache-test",
                    "code": {"text": "Test"},
                    "subject": {"reference": "Patient/pat-1"},
                }
            )
        ]
    )

    # UNCHANGED upsert keeps warm cache intact
    client.execute_query = AsyncMock(
        return_value=[
            {
                "id": "cond-node-1",
                "uid": "Condition/cond-cache-test",
                "resource_id": "cond-cache-test",
                "action": "UNCHANGED",
            }
        ]
    )
    await svc.upsert_relevant_resources(cond_bundle)
    assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-1", False, ""), ttl_sec=300) is not None
    assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-2", False, ""), ttl_sec=300) is not None

    # UPDATED non-Encounter node clears warm cache
    client.execute_query = AsyncMock(
        return_value=[
            {
                "id": "cond-node-1",
                "uid": "Condition/cond-cache-test",
                "resource_id": "cond-cache-test",
                "action": "UPDATE",
            }
        ]
    )
    await svc.upsert_relevant_resources(cond_bundle)
    assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-1", False, ""), ttl_sec=300) is None
    assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-2", False, ""), ttl_sec=300) is None

    # Re-warm both entries; GROUP_NOT_FOUND does not evict
    client.execute_query = AsyncMock(side_effect=[[row1], [row2]])
    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        await svc.get_encounter_clinical_context("enc-uuid-1")
        await svc.get_encounter_clinical_context("enc-uuid-2")
    client.execute_query = AsyncMock(return_value=[])
    res_missing = await svc.link_encounter_to_group("enc-uuid-1", "grp-missing")
    assert res_missing["status"] == "GROUP_NOT_FOUND"
    assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-1", False, ""), ttl_sec=300) is not None

    # LINKED invalidates only target encounter
    client.execute_query = AsyncMock(
        side_effect=[
            [{"id": "grp-a", "action": "CREATE", "is_active": True}],
            [
                {
                    "id": "rel-1",
                    "type": "BELONGS_TO",
                    "start_node_id": "enc-uuid-1",
                    "end_node_id": "grp-a",
                    "action": "CREATE",
                }
            ],
        ]
    )
    res_linked = await svc.link_encounter_to_group("enc-uuid-1", "grp-a")
    assert res_linked["status"] == "LINKED"
    assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-1", False, ""), ttl_sec=300) is None
    assert _ENCOUNTER_CONTEXT_CACHE.get(("enc-uuid-2", False, ""), ttl_sec=300) is not None


@pytest.mark.anyio
async def test_diagnostic_report_html_sanitization():
    malicious_html = (
        "<!DOCTYPE html><html><head><title>SecretTitle</title><style>body{display:none}</style></head>"
        "<body><!-- comment -->"
        "<h2>Findings</h2>"
        "<script>alert(1)</script>"
        '<iframe src="https://evil.example">frame-text</iframe>'
        '<svg onload="alert(1)"><circle/></svg>'
        '<embed src="https://evil.example/x">'
        '<input value="pw">'
        '<p onclick="alert(1)" style="color:red">Normal &amp; clear &lt;ok&gt;</p>'
        '<a href="javascript:alert(1)" onclick="alert(2)">BadJS</a>'
        '<a href="java\tscript:alert(1)">BadObf</a>'
        '<a href="data:text/html,<script>1</script>">BadData</a>'
        '<a href="//evil.example/x">ProtoRel</a>'
        '<a href="https://hospital.example/doc?a=1&b=2" style="x">GoodLink</a>'
        '<a href="mailto:rad@hospital.example">Mail</a>'
        '<table style="x"><tr onclick="y"><td colspan="2" scope="col" data-evil="z">Cell</td></tr></table>'
        "<div><b>Unclosed"
        "</body></html>"
    )
    script_only_html = "<!DOCTYPE html><html><script>alert(1)</script></html>"

    row = _sample_encounter_row()
    row["diagnostic_reports_props"][0]["resource"] = json.dumps(
        {
            "resourceType": "DiagnosticReport",
            "id": "dr-101",
            "presentedForm": [
                {
                    "contentType": "text/html",
                    "title": "Malicious",
                    "data": base64.b64encode(malicious_html.encode("utf-8")).decode("ascii"),
                },
                {
                    "contentType": "text/html",
                    "title": "ScriptOnly",
                    "data": base64.b64encode(script_only_html.encode("utf-8")).decode("ascii"),
                },
            ],
        }
    )

    client = MagicMock()
    client.execute_query = AsyncMock(return_value=[row])
    svc = FhirService(client=client)
    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        ctx = await svc.get_encounter_clinical_context("enc-uuid-1", accessible_group_ids=["grp-a"])

    assert ctx is not None
    by_title = {att.title: att for att in ctx.diagnostic_reports[0].attachments}
    cleaned = by_title["Malicious"].html_content or ""

    for forbidden in (
        "<script",
        "alert(1)",
        "alert(2)",
        "<style",
        "display:none",
        "<iframe",
        "frame-text",
        "<svg",
        "<embed",
        "<input",
        "onclick",
        "onload",
        "style=",
        "javascript:",
        "data:text/html",
        "//evil.example",
        "data-evil",
        "<!--",
        "SecretTitle",
        "<!DOCTYPE",
    ):
        assert forbidden not in cleaned

    assert "<h2>Findings</h2>" in cleaned
    assert "<p>Normal &amp; clear &lt;ok&gt;</p>" in cleaned
    assert 'href="https://hospital.example/doc?a=1&amp;b=2"' in cleaned
    assert 'rel="noopener noreferrer"' in cleaned
    assert 'href="mailto:rad@hospital.example"' in cleaned
    assert '<td colspan="2" scope="col">Cell</td>' in cleaned
    assert "<div><b>Unclosed</b></div>" in cleaned

    assert by_title["ScriptOnly"].html_content is None
    assert by_title["ScriptOnly"].note is not None
    assert ctx.diagnostic_reports[0].has_html_attachment is True


@pytest.mark.anyio
async def test_fetch_relevant_resources_of_study_accession_fallback():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/ImagingStudy"):
            return httpx.Response(200, json={"resourceType": "Bundle", "entry": []})
        if path.endswith("/ServiceRequest"):
            assert "ACC-FALLBACK" in request.url.params.get("identifier", "")
            return httpx.Response(
                200,
                json={
                    "resourceType": "Bundle",
                    "entry": [
                        {
                            "resource": {
                                "resourceType": "ServiceRequest",
                                "id": "sr-fb-1",
                                "status": "active",
                                "intent": "order",
                                "code": {"text": "CT Head"},
                                "subject": {"reference": "Patient/pat-fb-1"},
                                "encounter": {"reference": "Encounter/enc-fb-1"},
                            }
                        }
                    ],
                },
            )
        if path.endswith("/Encounter"):
            return httpx.Response(
                200,
                json={
                    "resourceType": "Bundle",
                    "entry": [
                        {
                            "resource": {
                                "resourceType": "Encounter",
                                "id": "enc-fb-1",
                                "status": "finished",
                                "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
                                "subject": {"reference": "Patient/pat-fb-1"},
                            }
                        }
                    ],
                },
            )
        if path.endswith("/Patient/pat-fb-1"):
            return httpx.Response(200, json={"resourceType": "Patient", "id": "pat-fb-1"})
        return httpx.Response(200, json={"resourceType": "Bundle", "entry": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        svc = FhirService(fetcher=FHIRBatchFetcher(base_url="http://fhir.test", client=http_client))
        res = await svc.fetch_relevant_resources_of_study(
            "1.2.840.9999",
            accession_number="ACC-FALLBACK",
            accession_system="http://hosp.org/acc",
        )

    assert res.encounter is not None and res.encounter.id == "enc-fb-1"
    assert len(res.serviceRequests) == 1
    assert res.serviceRequests[0].id == "sr-fb-1"
    assert res.patient is not None and res.patient.id == "pat-fb-1"


def test_rest_api_fhir_endpoints():
    from gosmart_graphite.core.auth_dependency import get_current_group_context, get_current_user

    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: {"id": "u-1", "system_roles": ["PLATFORM_ADMIN"]}
    app.dependency_overrides[get_current_group_context] = lambda: None
    client = TestClient(app)

    row = _sample_encounter_row()
    mock_query = AsyncMock(return_value=[row])
    with (
        patch.object(fhir_service.client, "execute_query", new=mock_query),
        patch("gosmart_graphite.service.fhir_service.record_audit"),
    ):
        r_ctx = client.get("/api/v1/fhir/encounters/enc-uuid-1/context")
        assert r_ctx.status_code == 200
        body = r_ctx.json()
        assert body["encounter"]["fhir_ref"] == "Encounter/enc-101"
        assert body["cache_hit"] is False

        r_bad = client.get("/api/v1/fhir/encounters/enc-uuid-1/context?resource_types=NotAType")
        assert r_bad.status_code == 400

    with patch("gosmart_graphite.service.fhir_service.record_audit"):
        r_loc_bad = client.get("/api/v1/fhir/service-requests/locate")
        assert r_loc_bad.status_code == 400

    with (
        patch.object(
            fhir_service.client,
            "execute_query",
            new=AsyncMock(return_value=[{"matched_studies": [], "sr_hits": [], "is_hits": []}]),
        ),
        patch("gosmart_graphite.service.fhir_service.record_audit"),
    ):
        r_loc_404 = client.get("/api/v1/fhir/service-requests/locate?study_instance_uid=1.2.999")
        assert r_loc_404.status_code == 404
        assert "FHIR ingestion" in r_loc_404.json()["detail"]


@pytest.mark.anyio
async def test_mcp_fhir_tools_and_execute_cypher_admin_gate():
    tools = await mcp.list_tools()
    tool_names = [t.name for t in tools]
    assert "locate_imaging_order" in tool_names
    assert "get_encounter_clinical_context" in tool_names

    # Non-admin denied on execute_cypher
    token = _current_mcp_user.set({"id": "user-non-admin", "system_roles": ["USER"]})
    try:
        with pytest.raises(ToolError, match="PLATFORM_ADMIN"):
            await mcp.call_tool("execute_cypher", {"query": "MATCH (n) RETURN n LIMIT 1"})
    finally:
        _current_mcp_user.reset(token)

    # Admin allowed on execute_cypher
    token = _current_mcp_user.set({"id": "user-admin", "system_roles": ["PLATFORM_ADMIN"]})
    try:
        with patch(
            "gosmart_graphite.service.mcp_service.graph_service.execute_custom_query", new=AsyncMock(return_value=[])
        ):
            r_admin = await mcp.call_tool("execute_cypher", {"query": "MATCH (n) RETURN n LIMIT 1"})
            assert not r_admin.is_error
    finally:
        _current_mcp_user.reset(token)

    # get_encounter_clinical_context & locate_imaging_order via MCP with ReBAC
    token = _current_mcp_user.set({"id": "user-grp-a", "system_roles": ["USER"]})
    try:
        with (
            patch.object(
                group_service,
                "get_effective_accessible_groups",
                new=AsyncMock(return_value=[{"id": "grp-a"}]),
            ),
            patch.object(fhir_service.client, "execute_query", new=AsyncMock(return_value=[_sample_encounter_row()])),
            patch("gosmart_graphite.service.fhir_service.record_audit"),
        ):
            r_ctx = await mcp.call_tool(
                "get_encounter_clinical_context",
                {"encounter_id": "enc-uuid-1", "resource_types": ["Condition"]},
            )
            assert not r_ctx.is_error
            payload = json.loads(r_ctx.content[0].text)
            assert payload["encounter"]["fhir_ref"] == "Encounter/enc-101"
            assert len(payload["conditions"]) == 1
            assert payload["observations"] == []

        with (
            patch.object(
                group_service,
                "get_effective_accessible_groups",
                new=AsyncMock(return_value=[{"id": "grp-a"}]),
            ),
            patch.object(
                fhir_service.client,
                "execute_query",
                new=AsyncMock(return_value=[{"matched_studies": [], "sr_hits": [], "is_hits": []}]),
            ),
            patch("gosmart_graphite.service.fhir_service.record_audit"),
        ):
            with pytest.raises(ToolError, match="FHIR ingestion"):
                await mcp.call_tool("locate_imaging_order", {"patient_id": "MRN-MISSING"})
    finally:
        _current_mcp_user.reset(token)
