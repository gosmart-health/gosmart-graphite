"""Unit tests for ORU^R01 targeted FHIR fetching and FhirActor retry/scope behavior."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from fhir.resources.R4B.condition import Condition
from fhir.resources.R4B.diagnosticreport import DiagnosticReport
from fhir.resources.R4B.encounter import Encounter

from gosmart_graphite.actor.fhir_actor import FhirActor
from gosmart_graphite.model.actor_message import FhirFetchScope, FhirIngestionMessage
from gosmart_graphite.service.fhir_service import EncRelevantResources, FhirService


def test_fetch_oru_resources_filters_report_statuses_and_detects_encounter_completion() -> None:
    async def _run() -> None:
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_resource_bundle = AsyncMock()

        async def _fake_bundle(path: str, params=None):
            if path == "ServiceRequest":
                return [
                    {
                        "resourceType": "ServiceRequest",
                        "id": "sr-1",
                        "status": "active",
                        "intent": "order",
                        "subject": {"reference": "Patient/p-1"},
                        "encounter": {"reference": "Encounter/enc-1"},
                        "identifier": [{"value": "ACC-100"}],
                    }
                ]
            if path == "Encounter":
                return [
                    {
                        "resourceType": "Encounter",
                        "id": "enc-1",
                        "status": "finished",
                        "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
                    }
                ]
            if path == "Condition":
                return [
                    {
                        "resourceType": "Condition",
                        "id": "cond-1",
                        "subject": {"reference": "Patient/p-1"},
                        "encounter": {"reference": "Encounter/enc-1"},
                    }
                ]
            if path == "DiagnosticReport":
                if params and "encounter" in params:
                    return [
                        {
                            "resourceType": "DiagnosticReport",
                            "id": "dr-prelim",
                            "status": "preliminary",
                            "code": {"text": "CT Chest"},
                        },
                        {
                            "resourceType": "DiagnosticReport",
                            "id": "dr-cancelled",
                            "status": "cancelled",
                            "code": {"text": "Cancelled Report"},
                        },
                    ]
                return [
                    {
                        "resourceType": "DiagnosticReport",
                        "id": "dr-final",
                        "status": "final",
                        "code": {"text": "CT Chest Final"},
                    },
                    {
                        "resourceType": "DiagnosticReport",
                        "id": "dr-corrected",
                        "status": "corrected",
                        "code": {"text": "CT Chest Corrected"},
                    },
                ]
            return []

        mock_fetcher.fetch_resource_bundle.side_effect = _fake_bundle
        svc = FhirService(fetcher=mock_fetcher)
        res = await svc.fetch_oru_resources_by_accession("ACC-100", accession_system="urn:hosp:acc")

        assert res.encounter is not None
        assert res.encounter.id == "enc-1"
        assert res.encounter.status == "finished"
        assert [c.id for c in res.conditions] == ["cond-1"]
        assert sorted(r.id for r in res.diagnostic_reports) == ["dr-corrected", "dr-final", "dr-prelim"]
        assert not res.imaging_studies
        assert not res.observations
        assert not res.procedures
        assert not res.serviceRequests

        # Verify ServiceRequest identifier query included accession_system
        sr_call = [c for c in mock_fetcher.fetch_resource_bundle.call_args_list if c.args[0] == "ServiceRequest"][0]
        assert sr_call.args[1] == {"identifier": "ACC-100,urn:hosp:acc|ACC-100"}

    asyncio.run(_run())


def test_fhir_actor_processes_accession_only_oru_message_and_retries_transient_error() -> None:
    fake_resources = EncRelevantResources(
        encounter=Encounter.model_validate(
            {
                "resourceType": "Encounter",
                "id": "enc-oru-1",
                "status": "finished",
                "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "IMP"},
            }
        ),
        conditions=[
            Condition.model_validate(
                {"resourceType": "Condition", "id": "cond-oru-1", "subject": {"reference": "Patient/p-1"}}
            )
        ],
        diagnostic_reports=[
            DiagnosticReport.model_validate(
                {"resourceType": "DiagnosticReport", "id": "dr-oru-1", "status": "final", "code": {"text": "XR Chest"}}
            )
        ],
    )

    mock_svc = MagicMock(spec=FhirService)
    mock_svc.fetcher = MagicMock()
    mock_svc.fetcher.close = AsyncMock()
    mock_svc.fetch_oru_resources_by_accession = AsyncMock(
        side_effect=[
            httpx.TimeoutException("transient timeout"),
            fake_resources,
        ]
    )
    mock_svc.fetch_relevant_resources_of_study = AsyncMock()
    mock_svc.upsert_relevant_resources = AsyncMock(
        return_value={
            "nodes": [{"label": "Encounter", "id": "enc-node-1"}],
            "node_ids": ["enc-node-1"],
            "relationships": [],
            "relationship_ids": [],
        }
    )
    mock_svc.link_encounter_to_group = AsyncMock(
        return_value={"linked": True, "relationship": {"id": "rel-1", "action": "CREATE"}}
    )

    actor_ref = FhirActor.start(fhir_service=mock_svc)
    try:
        with (
            patch("gosmart_graphite.actor.fhir_actor.time.sleep") as mock_sleep,
            patch("gosmart_graphite.actor.fhir_actor.notify_text_index") as mock_idx,
            patch("gosmart_graphite.actor.fhir_actor.invalidate_encounter_context_cache") as mock_invalidate,
        ):
            result = actor_ref.ask(
                FhirIngestionMessage(
                    accession_number="ACC-ORU-99",
                    study_uid="",  # accession-only!
                    group_id="grp-oru-1",
                    resource_scope=FhirFetchScope.ORU_REPORT,
                    trigger_source="hl7:ORU^R01:MSG99",
                )
            )
    finally:
        actor_ref.stop()

    assert result["success"] is True
    assert result["status"] == "SUCCESS"
    assert mock_svc.fetch_oru_resources_by_accession.call_count == 2
    mock_svc.fetch_relevant_resources_of_study.assert_not_called()
    mock_sleep.assert_called_once()
    mock_idx.assert_called_once()
    mock_invalidate.assert_called_once_with(["enc-node-1"])
