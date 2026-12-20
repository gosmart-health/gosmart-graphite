import io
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
