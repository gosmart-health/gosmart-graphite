"""Integration tests for deterministic Encounter clinical context and ServiceRequest locator against Neo4j."""

from __future__ import annotations

import base64

import pytest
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

from gosmart_graphite.db.neo4j import neo4j_client
from gosmart_graphite.model.auth import GroupNode
from gosmart_graphite.model.dicom import DicomHierarchy, InstanceModel, PatientModel, SeriesModel, StudyModel
from gosmart_graphite.service.fhir_service import (
    EncRelevantResources,
    FhirService,
    ServiceRequestNotFoundError,
    invalidate_encounter_context_cache,
)
from gosmart_graphite.service.graph_service import graph_service


@pytest.mark.anyio
async def test_encounter_context_and_locator_end_to_end():
    """Verify Encounter traversal, direct-only exclusion, attachments, locator, ReBAC, and cache invalidation."""
    if not await neo4j_client.verify_connectivity():
        pytest.skip(f"Neo4j database is not reachable at {neo4j_client.settings.DB_CONNECTION_URI}")

    test_id = "test_fhir_context_e2e"
    svc = FhirService()
    invalidate_encounter_context_cache()

    # Clear test-created data BEFORE running (per AGENTS.md §4 so post-run inspection works)
    await svc.cleanup_upserted_resources(test_id=test_id)
    await graph_service.cleanup_test_data(test_id)

    grp_a = GroupNode(name="FHIR Test Clinic A", code="FHIR_TEST_A", test_id=test_id)
    grp_b = GroupNode(name="FHIR Test Clinic B", code="FHIR_TEST_B", test_id=test_id)
    for grp in (grp_a, grp_b):
        await neo4j_client.execute_query(
            """
            MERGE (g:Group {id: $id})
            SET g.name = $name, g.code = $code, g.is_active = true, g.test_id = $test_id, g.Action = 'CREATE'
            """,
            {"id": grp.id, "name": grp.name, "code": grp.code, "test_id": test_id},
        )

    study_uid = "1.2.840.99999999.31.1"
    dicom_h = DicomHierarchy(
        patient=PatientModel(patient_id="MRN-CTX-001", patient_name="CTX^JANE"),
        study=StudyModel(
            study_instance_uid=study_uid,
            accession_number="ACC-CTX-001",
            study_description="CT Chest Context Test",
        ),
        series=SeriesModel(series_instance_uid=f"{study_uid}.1", modality="CT"),
        instance=InstanceModel(
            sop_instance_uid=f"{study_uid}.1.1",
            sop_class_uid="1.2.840.10008.5.1.4.1.1.2",
        ),
        test_id=test_id,
        acted_by="pytest",
        group_id=grp_a.id,
    )
    await graph_service.save_hierarchy(dicom_h)

    plain_b64 = base64.b64encode(b"FINDINGS:\nClear lungs.\nIMPRESSION:\nNormal.").decode("ascii")
    html_b64 = base64.b64encode(b"<!DOCTYPE html><html><body><p>HTML Report</p></body></html>").decode("ascii")
    pdf_b64 = base64.b64encode(b"%PDF-1.7\nfake-pdf").decode("ascii")

    resources = EncRelevantResources(
        patient=Patient.model_validate(
            {
                "resourceType": "Patient",
                "id": "pat-ctx-1",
                "active": True,
                "identifier": [{"system": "http://hosp.org/mrn", "value": "MRN-CTX-001"}],
                "name": [{"given": ["Jane"], "family": "Ctx"}],
                "managingOrganization": {"reference": "Organization/org-ctx-1"},
            }
        ),
        encounter=Encounter.model_validate(
            {
                "resourceType": "Encounter",
                "id": "enc-ctx-1",
                "status": "finished",
                "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
                "subject": {"reference": "Patient/pat-ctx-1"},
                "location": [{"location": {"reference": "Location/loc-ctx-1"}}],
                "serviceProvider": {"reference": "Organization/org-ctx-1"},
            }
        ),
        conditions=[
            Condition.model_validate(
                {
                    "resourceType": "Condition",
                    "id": "cond-ctx-1",
                    "clinicalStatus": {
                        "coding": [
                            {"system": "http://terminology.hl7.org/CodeSystem/condition-clinical", "code": "active"}
                        ]
                    },
                    "code": {
                        "text": "Solitary pulmonary nodule",
                        "coding": [{"system": "http://hl7.org/fhir/sid/icd-10-cm", "code": "R91.1"}],
                    },
                    "subject": {"reference": "Patient/pat-ctx-1"},
                    "encounter": {"reference": "Encounter/enc-ctx-1"},
                }
            )
        ],
        observations=[
            Observation.model_validate(
                {
                    "resourceType": "Observation",
                    "id": "obs-ctx-parent",
                    "status": "final",
                    "code": {"coding": [{"system": "http://loinc.org", "code": "85354-9", "display": "BP panel"}]},
                    "subject": {"reference": "Patient/pat-ctx-1"},
                    "encounter": {"reference": "Encounter/enc-ctx-1"},
                    "hasMember": [{"reference": "Observation/obs-ctx-child-no-enc"}],
                }
            ),
            # Intentionally omits `encounter` to verify direct-Encounter-only traversal excludes it
            Observation.model_validate(
                {
                    "resourceType": "Observation",
                    "id": "obs-ctx-child-no-enc",
                    "status": "final",
                    "code": {"coding": [{"system": "http://loinc.org", "code": "8480-6", "display": "Systolic BP"}]},
                    "subject": {"reference": "Patient/pat-ctx-1"},
                    "valueQuantity": {"value": 122.0, "unit": "mmHg"},
                }
            ),
        ],
        procedures=[
            Procedure.model_validate(
                {
                    "resourceType": "Procedure",
                    "id": "proc-ctx-1",
                    "status": "completed",
                    "code": {
                        "text": "Chest CT",
                        "coding": [{"system": "http://www.ama-assn.org/go/cpt", "code": "71260"}],
                    },
                    "subject": {"reference": "Patient/pat-ctx-1"},
                    "encounter": {"reference": "Encounter/enc-ctx-1"},
                }
            )
        ],
        serviceRequests=[
            ServiceRequest.model_validate(
                {
                    "resourceType": "ServiceRequest",
                    "id": "sr-ctx-1",
                    "status": "active",
                    "intent": "order",
                    "identifier": [{"system": "http://hosp.org/acc", "value": "ACC-CTX-001"}],
                    "code": {"coding": [{"system": "http://loinc.org", "code": "24627-2", "display": "CT Chest"}]},
                    "subject": {"reference": "Patient/pat-ctx-1"},
                    "encounter": {"reference": "Encounter/enc-ctx-1"},
                    "requester": {"reference": "Practitioner/pr-ctx-1"},
                }
            )
        ],
        imaging_studies=[
            ImagingStudy.model_validate(
                {
                    "resourceType": "ImagingStudy",
                    "id": "is-ctx-1",
                    "status": "available",
                    "identifier": [{"system": "urn:ietf:rfc:3986", "value": f"urn:oid:{study_uid}"}],
                    "description": "Chest CT Study",
                    "subject": {"reference": "Patient/pat-ctx-1"},
                    "encounter": {"reference": "Encounter/enc-ctx-1"},
                    "basedOn": [{"reference": "ServiceRequest/sr-ctx-1"}],
                }
            )
        ],
        diagnostic_reports=[
            DiagnosticReport.model_validate(
                {
                    "resourceType": "DiagnosticReport",
                    "id": "dr-ctx-1",
                    "status": "final",
                    "code": {"coding": [{"system": "http://loinc.org", "code": "24627-2", "display": "CT Chest"}]},
                    "subject": {"reference": "Patient/pat-ctx-1"},
                    "encounter": {"reference": "Encounter/enc-ctx-1"},
                    "presentedForm": [
                        {"contentType": "text/plain", "title": "Text", "data": plain_b64},
                        {"contentType": "text/html", "title": "HTML", "data": html_b64},
                        {"contentType": "application/pdf", "title": "PDF", "data": pdf_b64},
                    ],
                }
            )
        ],
        locations=[Location.model_validate({"resourceType": "Location", "id": "loc-ctx-1", "name": "CT Suite"})],
        organizations=[
            Organization.model_validate({"resourceType": "Organization", "id": "org-ctx-1", "name": "Ctx Hospital"})
        ],
        practitioners=[
            Practitioner.model_validate(
                {"resourceType": "Practitioner", "id": "pr-ctx-1", "name": [{"text": "Dr. Ctx"}]}
            )
        ],
    )

    upsert = await svc.upsert_relevant_resources(resources, test_id=test_id, acted_by="pytest")
    enc_node_id = next(n["id"] for n in upsert["nodes"] if n["label"] == "Encounter")

    # 1. Before linking Encounter -> Group, fallback ReBAC grants grp_a via Study/Patient
    ctx_fallback = await svc.get_encounter_clinical_context(
        enc_node_id,
        accessible_group_ids=[grp_a.id],
        test_id=test_id,
    )
    assert ctx_fallback is not None
    assert (
        await svc.get_encounter_clinical_context(enc_node_id, accessible_group_ids=[grp_b.id], test_id=test_id) is None
    )

    # 2. Direct-Encounter only: unlinked child observation excluded
    obs_refs = [o.fhir_ref for o in ctx_fallback.observations]
    assert obs_refs == ["Observation/obs-ctx-parent"]
    assert ctx_fallback.conditions[0].fhir_ref == "Condition/cond-ctx-1"
    assert ctx_fallback.diagnostic_reports[0].has_html_attachment is True
    assert ctx_fallback.diagnostic_reports[0].has_binary_attachment is True
    assert len(ctx_fallback.locations) == 1
    assert len(ctx_fallback.organizations) == 1
    assert len(ctx_fallback.practitioners) == 1

    # 3. Second call hits cache
    ctx_hit = await svc.get_encounter_clinical_context(enc_node_id, accessible_group_ids=[grp_a.id], test_id=test_id)
    assert ctx_hit is not None and ctx_hit.cache_hit is True

    # 4. Link Encounter explicitly to grp_a and verify automatic cache invalidation + strict ReBAC
    await svc.link_encounter_to_group(enc_node_id, grp_a.id, test_id=test_id, acted_by="pytest")
    ctx_after_link = await svc.get_encounter_clinical_context(
        enc_node_id,
        accessible_group_ids=[grp_a.id],
        test_id=test_id,
    )
    assert ctx_after_link is not None
    assert ctx_after_link.cache_hit is False
    assert (
        await svc.get_encounter_clinical_context(enc_node_id, accessible_group_ids=[grp_b.id], test_id=test_id) is None
    )

    # 5. Locate ServiceRequest by study_uid, accession_number, and patient_id
    for kwargs in (
        {"study_instance_uid": study_uid},
        {"accession_number": "ACC-CTX-001"},
        {"patient_id": "MRN-CTX-001"},
    ):
        located = await svc.locate_service_requests(
            include_context=True,
            accessible_group_ids=[grp_a.id],
            test_id=test_id,
            **kwargs,
        )
        assert len(located.encounters) == 1
        assert located.encounters[0].encounter.id == enc_node_id
        assert located.encounters[0].service_requests[0].fhir_ref == "ServiceRequest/sr-ctx-1"
        assert located.encounters[0].imaging_studies[0].fhir_ref == "ImagingStudy/is-ctx-1"
        assert located.encounters[0].clinical_context is not None

    # 6. Soft-delete Condition node invalidates cache and hides deleted node
    cond_node_id = next(n["id"] for n in upsert["nodes"] if n["label"] == "Condition")
    await graph_service.soft_delete_node(cond_node_id, acted_by="pytest")
    ctx_after_delete = await svc.get_encounter_clinical_context(
        enc_node_id,
        accessible_group_ids=[grp_a.id],
        test_id=test_id,
    )
    assert ctx_after_delete is not None
    assert ctx_after_delete.cache_hit is False
    assert ctx_after_delete.conditions == []

    # 7. Missing study raises ServiceRequestNotFoundError
    with pytest.raises(ServiceRequestNotFoundError, match="FHIR ingestion"):
        await svc.locate_service_requests(study_instance_uid="1.2.840.99999999.missing", test_id=test_id)


@pytest.mark.anyio
async def test_locator_cross_tenant_isolation_and_upsert_invalidation_e2e():
    """Verify cross-tenant locator isolation (same accession/patient) and direct upsert cache invalidation."""
    if not await neo4j_client.verify_connectivity():
        pytest.skip(f"Neo4j database is not reachable at {neo4j_client.settings.DB_CONNECTION_URI}")

    test_id = "test_fhir_context_cross_tenant"
    svc = FhirService()
    invalidate_encounter_context_cache()

    # Clear test-created data BEFORE running (per AGENTS.md §4)
    await svc.cleanup_upserted_resources(test_id=test_id)
    await graph_service.cleanup_test_data(test_id)

    grp_a = GroupNode(name="CT Tenant A", code="FHIR_CT_A", test_id=test_id)
    grp_b = GroupNode(name="CT Tenant B", code="FHIR_CT_B", test_id=test_id)
    grp_c = GroupNode(name="CT Tenant C", code="FHIR_CT_C", test_id=test_id)
    for grp in (grp_a, grp_b, grp_c):
        await neo4j_client.execute_query(
            """
            MERGE (g:Group {id: $id})
            SET g.name = $name, g.code = $code, g.is_active = true, g.test_id = $test_id, g.Action = 'CREATE'
            """,
            {"id": grp.id, "name": grp.name, "code": grp.code, "test_id": test_id},
        )

    shared_acc = "ACC-SHARED-31"
    shared_mrn = "MRN-SHARED-31"
    study_uid_a = "1.2.840.99999999.31.101"
    study_uid_b = "1.2.840.99999999.31.102"

    for study_uid, grp_id, pat_name in (
        (study_uid_a, grp_a.id, "SHARED^ALICE"),
        (study_uid_b, grp_b.id, "SHARED^BOB"),
    ):
        await graph_service.save_hierarchy(
            DicomHierarchy(
                patient=PatientModel(patient_id=shared_mrn, patient_name=pat_name),
                study=StudyModel(study_instance_uid=study_uid, accession_number=shared_acc),
                series=SeriesModel(series_instance_uid=f"{study_uid}.1", modality="CT"),
                instance=InstanceModel(
                    sop_instance_uid=f"{study_uid}.1.1",
                    sop_class_uid="1.2.840.10008.5.1.4.1.1.2",
                ),
                test_id=test_id,
                acted_by="pytest",
                group_id=grp_id,
            )
        )

    up_a = await svc.upsert_relevant_resources(
        EncRelevantResources(
            patient=Patient.model_validate(
                {
                    "resourceType": "Patient",
                    "id": "pat-ct-a",
                    "identifier": [{"system": "http://hosp.org/mrn", "value": shared_mrn}],
                }
            ),
            encounter=Encounter.model_validate(
                {
                    "resourceType": "Encounter",
                    "id": "enc-ct-a",
                    "status": "finished",
                    "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
                    "subject": {"reference": "Patient/pat-ct-a"},
                }
            ),
            serviceRequests=[
                ServiceRequest.model_validate(
                    {
                        "resourceType": "ServiceRequest",
                        "id": "sr-ct-a",
                        "status": "active",
                        "intent": "order",
                        "identifier": [{"system": "http://hosp.org/acc", "value": shared_acc}],
                        "subject": {"reference": "Patient/pat-ct-a"},
                        "encounter": {"reference": "Encounter/enc-ct-a"},
                    }
                )
            ],
            imaging_studies=[
                ImagingStudy.model_validate(
                    {
                        "resourceType": "ImagingStudy",
                        "id": "is-ct-a",
                        "status": "available",
                        "identifier": [{"system": "urn:ietf:rfc:3986", "value": f"urn:oid:{study_uid_a}"}],
                        "subject": {"reference": "Patient/pat-ct-a"},
                        "encounter": {"reference": "Encounter/enc-ct-a"},
                        "basedOn": [{"reference": "ServiceRequest/sr-ct-a"}],
                    }
                )
            ],
        ),
        test_id=test_id,
        acted_by="pytest",
    )
    enc_a_id = next(n["id"] for n in up_a["nodes"] if n["label"] == "Encounter")
    await svc.link_encounter_to_group(enc_a_id, grp_a.id, test_id=test_id, acted_by="pytest")

    # Tenant B: unlinked ServiceRequest (no Encounter) fulfilled ONLY by Study B + unowned accession-only ServiceRequest
    # Inserted directly via Cypher so pre-existing accession-only cross-domain discovery does not cross-link tenants.
    await neo4j_client.execute_query(
        """
        MATCH (sb:Study {study_instance_uid: $study_uid_b, test_id: $test_id})
        CREATE (sr_b:ServiceRequest {
            id: 'sr-ct-b-unlinked-node',
            uid: 'fhir:test_fhir_context_cross_tenant:sr-ct-b-unlinked',
            resource_id: 'sr-ct-b-unlinked',
            status: 'active',
            intent: 'order',
            identifiers: ['|' + $shared_acc],
            test_id: $test_id,
            Action: 'CREATE'
        })
        CREATE (sr_u:ServiceRequest {
            id: 'sr-ct-unowned-node',
            uid: 'fhir:test_fhir_context_cross_tenant:sr-ct-unowned',
            resource_id: 'sr-ct-unowned',
            status: 'active',
            intent: 'order',
            identifiers: ['|' + $shared_acc],
            test_id: $test_id,
            Action: 'CREATE'
        })
        CREATE (is_b:ImagingStudy {
            id: 'is-ct-b-unlinked-node',
            uid: 'fhir:test_fhir_context_cross_tenant:is-ct-b-unlinked',
            resource_id: 'is-ct-b-unlinked',
            status: 'available',
            studyUid: $study_uid_b,
            test_id: $test_id,
            Action: 'CREATE'
        })
        CREATE (sr_b)-[:FULFILLED_BY {id: 'rel-ct-b-fb', test_id: $test_id, Action: 'CREATE'}]->(sb)
        CREATE (is_b)-[:REFERENCES_STUDY {id: 'rel-ct-b-rs', test_id: $test_id, Action: 'CREATE'}]->(sb)
        CREATE (is_b)-[:BASED_ON {id: 'rel-ct-b-bo', test_id: $test_id, Action: 'CREATE'}]->(sr_b)
        """,
        {"test_id": test_id, "study_uid_b": study_uid_b, "shared_acc": shared_acc},
    )

    # Tenant A must only see Study A and Encounter A's SR/IS
    located_a = await svc.locate_service_requests(
        accession_number=shared_acc,
        accessible_group_ids=[grp_a.id],
        test_id=test_id,
    )
    assert [s.study_instance_uid for s in located_a.matched_studies] == [study_uid_a]
    assert [e.encounter.id for e in located_a.encounters] == [enc_a_id]
    assert located_a.unlinked_service_requests == []
    assert located_a.unlinked_imaging_studies == []

    # Tenant C must not see existence of Tenant A/B patient
    with pytest.raises(ServiceRequestNotFoundError, match="No DICOM study/patient"):
        await svc.locate_service_requests(
            patient_id=shared_mrn,
            accessible_group_ids=[grp_c.id],
            test_id=test_id,
        )

    # Warm Encounter A cache, then directly upsert a new Condition linked to Encounter A -> must invalidate
    warm = await svc.get_encounter_clinical_context(enc_a_id, accessible_group_ids=[grp_a.id], test_id=test_id)
    assert warm is not None and warm.conditions == []
    hit = await svc.get_encounter_clinical_context(enc_a_id, accessible_group_ids=[grp_a.id], test_id=test_id)
    assert hit is not None and hit.cache_hit is True

    await svc.upsert_relevant_resources(
        EncRelevantResources(
            encounter=Encounter.model_validate(
                {
                    "resourceType": "Encounter",
                    "id": "enc-ct-a",
                    "status": "finished",
                    "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
                    "subject": {"reference": "Patient/pat-ct-a"},
                }
            ),
            conditions=[
                Condition.model_validate(
                    {
                        "resourceType": "Condition",
                        "id": "cond-ct-a-late",
                        "code": {"text": "Late diagnosis"},
                        "subject": {"reference": "Patient/pat-ct-a"},
                        "encounter": {"reference": "Encounter/enc-ct-a"},
                    }
                )
            ],
        ),
        test_id=test_id,
        acted_by="pytest",
    )
    refreshed = await svc.get_encounter_clinical_context(enc_a_id, accessible_group_ids=[grp_a.id], test_id=test_id)
    assert refreshed is not None
    assert refreshed.cache_hit is False
    assert [c.fhir_ref for c in refreshed.conditions] == ["Condition/cond-ct-a-late"]
