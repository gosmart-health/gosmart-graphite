"""Unit tests for the /api/v1/hl7 REST endpoints."""

from __future__ import annotations

from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from gosmart_graphite.api.v1.endpoints.hl7 import router as hl7_router
from gosmart_graphite.core.auth_dependency import get_current_group_context, get_current_user


def _build_test_client() -> TestClient:
    app = FastAPI()
    app.include_router(hl7_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: {"id": "admin-1", "username": "admin"}
    app.dependency_overrides[get_current_group_context] = lambda: {"id": "grp-api-1", "name": "Test Group"}
    return TestClient(app)


def test_hl7_status_endpoint() -> None:
    client = _build_test_client()
    resp = client.get("/api/v1/hl7/status")
    assert resp.status_code == 200
    data = resp.json()
    assert "is_running" in data
    assert "listeners" in data
    assert "ORU^R01" in data["registered_message_types"]


def test_hl7_simulate_oru_endpoint() -> None:
    client = _build_test_client()
    obr = "|".join(["OBR", "1", "", "", "CT^CT Head"] + [""] * 15 + ["ACC-SIM-1"] + [""] * 4 + ["P"])
    payload = "\r".join(
        [
            "MSH|^~\\&|SIM_RIS|SIM_FAC|GS|GS_FAC|20261229150000||ORU^R01|SIM-1|P|2.5.1",
            "PID|1||PAT-SIM",
            obr,
        ]
    )
    with (
        patch("gosmart_graphite.service.hl7_mllp_service.notify_fhir") as mock_notify,
        patch("gosmart_graphite.service.hl7_mllp_service.record_audit"),
    ):
        resp = client.post(
            "/api/v1/hl7/simulate",
            content=payload,
            headers={"Content-Type": "text/plain"},
        )
    assert resp.status_code == 200
    assert resp.headers["X-HL7-Status"] == "accepted"
    assert resp.headers["X-HL7-ACK-Code"] == "AA"
    assert "ACK^R01" in resp.text
    assert "MSA|AA|SIM-1|" in resp.text
    mock_notify.assert_called_once()
    assert mock_notify.call_args.kwargs["accession_number"] == "ACC-SIM-1"
    assert mock_notify.call_args.kwargs["group_id"] == "grp-api-1"
