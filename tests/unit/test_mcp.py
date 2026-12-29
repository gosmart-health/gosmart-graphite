import io
import json
from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage, generate_uid

from gosmart_graphite.service.dicomweb_service import dicomweb_service
from gosmart_graphite.service.graph_service import graph_service
from gosmart_graphite.service.group_service import group_service
from gosmart_graphite.service.mcp_service import _current_mcp_user, mcp
from gosmart_graphite.service.media_service import media_service


@pytest.mark.anyio
async def test_mcp_list_tools():
    tools = await mcp.list_tools()
    tool_names = [t.name for t in tools]
    assert "health_check" in tool_names
    assert "generate_mock_dicom" in tool_names
    assert "ingest_dicom_file" in tool_names
    assert "dump_dicom_instance" in tool_names
    assert "list_patients" in tool_names
    assert "list_studies" in tool_names
    assert "list_series" in tool_names
    assert "list_instances" in tool_names
    assert "get_patient_graph" in tool_names
    assert "execute_cypher" in tool_names
    assert "echo_scu" in tool_names


@pytest.mark.anyio
async def test_mcp_generate_mock_tool():
    # Mock the Neo4j hierarchy write so the unit test never reaches the external graph database.
    with patch.object(
        graph_service,
        "save_hierarchy",
        new=AsyncMock(return_value={"saved": True, "mock": True}),
    ) as mock_save:
        res = await mcp.call_tool(
            "generate_mock_dicom",
            {"patient_id": "MCP-TEST-01", "modality": "MR"},
        )
        assert res is not None
        assert not res.is_error
        assert len(res.content) >= 1
        mock_save.assert_awaited_once()


def _build_nested_dicom_bytes() -> tuple[str, bytes]:
    sop_uid = str(generate_uid())
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    file_meta.MediaStorageSOPInstanceUID = sop_uid
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset("mcp.dcm", {}, file_meta=file_meta, preamble=b"\0" * 128)
    ds.SOPClassUID = SecondaryCaptureImageStorage
    ds.SOPInstanceUID = sop_uid
    ds.PatientID = "MCP-DUMP-01"
    inner = FileDataset("inner.dcm", {})
    inner.ReferencedSOPInstanceUID = str(generate_uid())
    outer = FileDataset("outer.dcm", {})
    outer.ReferencedImageSequence = Sequence([inner])
    ds.ReferencedSeriesSequence = Sequence([outer])

    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    return sop_uid, buf.getvalue()


@pytest.mark.anyio
async def test_mcp_dump_dicom_instance_returns_raw_markdown():
    sop_uid, raw_bytes = _build_nested_dicom_bytes()
    with (
        patch.object(
            dicomweb_service,
            "find_instance_storage_info",
            return_value={"sop_instance_uid": sop_uid, "storage_uri": f"file:///tmp/{sop_uid}.dcm"},
        ),
        patch.object(media_service, "read", new=AsyncMock(return_value=raw_bytes)),
        patch("gosmart_graphite.service.dicom_dump_service.record_audit"),
    ):
        res = await mcp.call_tool("dump_dicom_instance", {"sop_instance_uid": sop_uid})

    assert not res.is_error
    assert len(res.content) >= 1
    text = res.content[0].text
    # Raw Markdown stream (not JSON-wrapped / escaped newlines)
    assert text.startswith(f"### DICOM Dump: `{sop_uid}`\n")
    assert "| Tag | VR | Length | Data | Description |" in text
    assert "`>(0008,1140)`" in text
    assert "`>>(0008,1155)`" in text


@pytest.mark.anyio
async def test_mcp_dump_dicom_instance_not_found_and_rebac():
    sop_uid = "2.25.0000000000"
    token = _current_mcp_user.set({"id": "user-mcp-1", "system_roles": ["USER"]})
    try:
        with (
            patch.object(
                group_service,
                "get_effective_accessible_groups",
                new=AsyncMock(return_value=[{"id": "grp-clinic-a"}]),
            ),
            patch.object(dicomweb_service, "find_instance_storage_info", return_value=None) as mock_find,
            patch("gosmart_graphite.service.dicom_dump_service.record_audit"),
        ):
            with pytest.raises(ToolError, match=f"DICOM instance '{sop_uid}' not found or not accessible"):
                await mcp.call_tool("dump_dicom_instance", {"sop_instance_uid": sop_uid})
    finally:
        _current_mcp_user.reset(token)

    mock_find.assert_called_once_with(sop_uid, None, None, ["grp-clinic-a"])


def _extract_payload(res):
    if res.structured_content is not None:
        # mcp>=2.4 returns dict payloads directly in structured_content without a "result" wrapper,
        # while list payloads remain wrapped as {"result": [...]}.
        if "result" in res.structured_content:
            if isinstance(res.structured_content["result"], list):
                return res.structured_content["result"]
            text_payload = json.loads(res.content[0].text)
            if "result" not in text_payload:
                result = res.structured_content["result"]
                if isinstance(result, dict):
                    assert result == text_payload
                return result
            assert res.structured_content == text_payload
            return res.structured_content
        text_payload = json.loads(res.content[0].text)
        assert res.structured_content == text_payload
        return res.structured_content
    return json.loads(res.content[0].text)


@pytest.mark.anyio
async def test_mcp_list_studies_structured_payload():
    sample_studies = [
        {
            "patient_id": "PT-001",
            "patient_name": "DOE^JANE",
            "patient_birth_date": "19800101",
            "patient_sex": "F",
            "study_instance_uid": "2.25.100",
            "study_date": "20261221",
            "study_time": "120000",
            "study_description": "Head CT",
            "accession_number": "ACC-001",
            "modalities": ["CT"],
            "num_series": 2,
            "num_instances": 42,
        }
    ]
    with patch.object(
        graph_service,
        "search_studies_qido",
        new=AsyncMock(return_value=sample_studies),
    ) as mock_search:
        res = await mcp.call_tool(
            "list_studies",
            {
                "patient_id": "PT-001",
                "patient_name": "DOE^JANE",
                "study_uid": "2.25.100",
                "study_date": "20261221",
                "accession_number": "ACC-001",
                "include_tests": True,
                "test_id": "test-mcp-studies",
                "limit": 10,
            },
        )

    assert not res.is_error
    payload = _extract_payload(res)
    assert payload == {"studies": sample_studies, "count": 1}
    assert len(payload["studies"][0]) == 12
    mock_search.assert_awaited_once_with(
        patient_id="PT-001",
        patient_name="DOE^JANE",
        study_uid="2.25.100",
        study_date="20261221",
        accession_number="ACC-001",
        include_tests=True,
        test_id="test-mcp-studies",
        accessible_group_ids=None,
        limit=10,
    )


@pytest.mark.anyio
async def test_mcp_list_series_structured_payload():
    sample_series = [
        {
            "study_instance_uid": "2.25.100",
            "series_instance_uid": "2.25.200",
            "series_number": 1,
            "modality": "MR",
            "series_description": "T1 Axial",
            "body_part_examined": "HEAD",
            "num_instances": 24,
        }
    ]
    with patch.object(
        graph_service,
        "search_series_qido",
        new=AsyncMock(return_value=sample_series),
    ) as mock_search:
        res = await mcp.call_tool(
            "list_series",
            {
                "study_uid": "2.25.100",
                "series_uid": "2.25.200",
                "modality": "MR",
                "include_tests": True,
                "test_id": "test-mcp-series",
                "limit": 15,
            },
        )

    assert not res.is_error
    payload = _extract_payload(res)
    assert payload == {"series": sample_series, "count": 1}
    assert len(payload["series"][0]) == 7
    mock_search.assert_awaited_once_with(
        study_uid="2.25.100",
        series_uid="2.25.200",
        modality="MR",
        include_tests=True,
        test_id="test-mcp-series",
        accessible_group_ids=None,
        limit=15,
    )


@pytest.mark.anyio
async def test_mcp_list_instances_structured_payload():
    sample_instances = [
        {
            "study_instance_uid": "2.25.100",
            "series_instance_uid": "2.25.200",
            "sop_instance_uid": "2.25.300",
            "sop_class_uid": "1.2.840.10008.5.1.4.1.1.4",
            "instance_number": 1,
            "storage_uri": "file:///tmp/2.25.300.dcm",
        }
    ]
    with patch.object(
        graph_service,
        "search_instances_qido",
        new=AsyncMock(return_value=sample_instances),
    ) as mock_search:
        res = await mcp.call_tool(
            "list_instances",
            {
                "study_uid": "2.25.100",
                "series_uid": "2.25.200",
                "sop_uid": "2.25.300",
                "include_tests": True,
                "test_id": "test-mcp-instances",
                "limit": 20,
            },
        )

    assert not res.is_error
    payload = _extract_payload(res)
    assert payload == {"instances": sample_instances, "count": 1}
    assert len(payload["instances"][0]) == 6
    mock_search.assert_awaited_once_with(
        study_uid="2.25.100",
        series_uid="2.25.200",
        sop_uid="2.25.300",
        include_tests=True,
        test_id="test-mcp-instances",
        accessible_group_ids=None,
        limit=20,
    )


@pytest.mark.anyio
async def test_mcp_list_tools_empty_and_rebac():
    token = _current_mcp_user.set({"id": "user-mcp-list", "system_roles": ["USER"]})
    try:
        with (
            patch.object(
                group_service,
                "get_effective_accessible_groups",
                new=AsyncMock(return_value=[{"id": "grp-clinic-b"}]),
            ),
            patch.object(graph_service, "search_studies_qido", new=AsyncMock(return_value=[])) as mock_studies,
            patch.object(graph_service, "search_series_qido", new=AsyncMock(return_value=[])) as mock_series,
            patch.object(graph_service, "search_instances_qido", new=AsyncMock(return_value=[])) as mock_instances,
        ):
            r_studies = await mcp.call_tool("list_studies", {})
            r_series = await mcp.call_tool("list_series", {})
            r_instances = await mcp.call_tool("list_instances", {})
    finally:
        _current_mcp_user.reset(token)

    assert _extract_payload(r_studies) == {"studies": [], "count": 0}
    assert _extract_payload(r_series) == {"series": [], "count": 0}
    assert _extract_payload(r_instances) == {"instances": [], "count": 0}
    assert mock_studies.await_args.kwargs["accessible_group_ids"] == ["grp-clinic-b"]
    assert mock_series.await_args.kwargs["accessible_group_ids"] == ["grp-clinic-b"]
    assert mock_instances.await_args.kwargs["accessible_group_ids"] == ["grp-clinic-b"]


@pytest.mark.anyio
async def test_mcp_list_patients_and_cypher_serialize_neo4j_datetime():
    from neo4j.time import DateTime as Neo4jDateTime

    ts = Neo4jDateTime(2026, 12, 21, 13, 50, 0, 0)
    sample_patients = [
        {
            "id": "p-1",
            "patient_id": "PT-001",
            "patient_name": "DOE^JANE",
            "patient_birth_date": "19800101",
            "patient_sex": "F",
            "groups": ["GoSmart Health"],
            "CreatedAt": ts,
            "ActedAt": ts,
            "ExpiresAt": None,
            "study_count": 1,
        }
    ]
    with (
        patch.object(graph_service, "list_patients", new=AsyncMock(return_value=sample_patients)) as mock_list_patients,
        patch.object(graph_service, "execute_custom_query", new=AsyncMock(return_value=sample_patients)),
    ):
        r_patients = await mcp.call_tool("list_patients", {"limit": 10})
        r_cypher = await mcp.call_tool("execute_cypher", {"query": "MATCH (p:Patient) RETURN p LIMIT 1"})

    assert not r_patients.is_error
    assert not r_cypher.is_error
    p_payload = _extract_payload(r_patients)
    c_payload = _extract_payload(r_cypher)
    assert p_payload[0]["CreatedAt"] == ts.iso_format()
    assert p_payload[0]["groups"] == ["GoSmart Health"]
    assert c_payload[0]["ActedAt"] == ts.iso_format()
    assert mock_list_patients.await_args.kwargs["accessible_group_ids"] is None


@pytest.mark.anyio
async def test_mcp_list_patients_enforces_rebac():
    token = _current_mcp_user.set({"id": "user-mcp-pat", "system_roles": ["USER"]})
    try:
        with (
            patch.object(
                group_service,
                "get_effective_accessible_groups",
                new=AsyncMock(return_value=[{"id": "grp-clinic-c"}]),
            ),
            patch.object(graph_service, "list_patients", new=AsyncMock(return_value=[])) as mock_list_patients,
        ):
            res = await mcp.call_tool("list_patients", {"limit": 5})
    finally:
        _current_mcp_user.reset(token)

    assert not res.is_error
    mock_list_patients.assert_awaited_once_with(
        limit=5,
        include_tests=False,
        test_id=None,
        accessible_group_ids=["grp-clinic-c"],
    )
