import io
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pydicom
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydicom.dataelem import DataElement
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.tag import Tag
from pydicom.uid import ExplicitVRLittleEndian, ImplicitVRLittleEndian, SecondaryCaptureImageStorage, generate_uid

from gosmart_graphite.api.v1.endpoints.dicom import router as dicom_router
from gosmart_graphite.core.auth_dependency import get_current_group_context, get_current_user
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.service.dicom_dump_service import (
    dump_dataset_to_markdown,
    dump_dicom_bytes_to_markdown,
)
from gosmart_graphite.service.dicomweb_service import dicomweb_service
from gosmart_graphite.service.group_service import group_service
from gosmart_graphite.service.media_service import media_service

SAMPLE_MR_PATH = (
    Path(__file__).resolve().parents[1] / "assets" / "mr" / "MR.2.25.10986282349447326157620829373816019196.dcm"
)


def _make_sample_dataset(
    *,
    implicit_vr: bool = False,
    with_sequences: bool = True,
    with_private: bool = True,
    with_pixel_data: bool = True,
) -> FileDataset:
    sop_uid = generate_uid()
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    file_meta.MediaStorageSOPInstanceUID = sop_uid
    file_meta.TransferSyntaxUID = ImplicitVRLittleEndian if implicit_vr else ExplicitVRLittleEndian

    ds = FileDataset("test.dcm", {}, file_meta=file_meta, preamble=b"\0" * 128)
    ds.SOPClassUID = SecondaryCaptureImageStorage
    ds.SOPInstanceUID = sop_uid
    ds.PatientID = "PAT-001"
    ds.PatientName = "DOE^JANE"
    ds.Modality = "MR"
    ds.Rows = 4
    ds.Columns = 4
    ds.FrameIncrementPointer = Tag(0x0018, 0x1063)  # AT VR

    if with_sequences:
        # 3-level nested sequence: (0008,1115) -> (0008,1140) -> (0040,A043)
        code_item = Dataset()
        code_item.CodeValue = "12345"
        code_item.CodingSchemeDesignator = "LN"
        code_item.CodeMeaning = "Test Code"

        img_item_1 = Dataset()
        img_item_1.ReferencedSOPClassUID = SecondaryCaptureImageStorage
        img_item_1.ReferencedSOPInstanceUID = generate_uid()
        img_item_1.ConceptNameCodeSequence = Sequence([code_item])

        img_item_2 = Dataset()
        img_item_2.ReferencedSOPClassUID = SecondaryCaptureImageStorage
        img_item_2.ReferencedSOPInstanceUID = generate_uid()

        series_item = Dataset()
        series_item.SeriesInstanceUID = generate_uid()
        series_item.ReferencedImageSequence = Sequence([img_item_1, img_item_2])

        ds.ReferencedSeriesSequence = Sequence([series_item])
        ds.ProcedureCodeSequence = Sequence([])  # Empty sequence

    if with_private:
        block = ds.private_block(0x0009, "MY_VENDOR_CREATOR", create=True)
        block.add_new(0x01, "LO", "VendorNote")

    if with_pixel_data:
        ds.PixelData = b"\x00\x01" * 16  # 32 bytes (OW)
        ds[0x7FE00010].VR = "OW"

    return ds


def _to_bytes(ds: FileDataset) -> bytes:
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    return buf.getvalue()


def test_dump_standard_tags_lengths_and_uid_only():
    ds = _make_sample_dataset(with_sequences=False, with_private=False, with_pixel_data=False)
    md = dump_dataset_to_markdown(ds)

    assert f"### DICOM Dump: `{ds.SOPInstanceUID}`" in md
    assert "| Tag | VR | Length | Data | Description |" in md
    assert "| :--- | :--- | ---: | :--- | :--- |" in md
    # File meta TransferSyntaxUID (0002,0010)
    assert f"| `(0002,0010)` | `UI` | {len(str(ExplicitVRLittleEndian)) + 1} | {ExplicitVRLittleEndian} |" in md
    assert "Transfer Syntax UID" in md
    # UID values must NOT append dictionary names (user confirmed UID only)
    assert "Explicit VR Little Endian" not in md
    # PatientID even-length padded value "PAT-001 " -> wire length 8
    assert "| `(0010,0020)` | `LO` | 8 | PAT-001 | Patient ID |" in md
    assert "| `(0010,0010)` | `PN` | 8 | DOE^JANE | Patient's Name |" in md
    # AT VR formatted as (GGGG,EEEE)
    assert "| `(0028,0009)` | `AT` | 4 | (0018,1063) | Frame Increment Pointer |" in md


def test_dump_include_file_meta_toggle():
    ds = _make_sample_dataset(with_sequences=False, with_private=False, with_pixel_data=False)
    md_with = dump_dataset_to_markdown(ds, include_file_meta=True)
    md_without = dump_dataset_to_markdown(ds, include_file_meta=False)

    assert "`(0002,0010)`" in md_with
    assert "`(0002,0010)`" not in md_without
    assert "`(0008,0018)`" in md_without


def test_dump_nested_sequences_and_item_rows():
    ds = _make_sample_dataset(with_sequences=True, with_private=False, with_pixel_data=False)
    md = dump_dataset_to_markdown(ds)

    assert "| `(0008,1115)` | `SQ` |" in md
    assert "*(1 item)*" in md
    assert "Referenced Series Sequence" in md
    # Depth 1 item & tag
    assert "| `>(FFFE,E000)` |  | " in md
    assert "| Item #1 |" in md
    assert "| `>(0008,1140)` | `SQ` |" in md
    assert "*(2 items)*" in md
    # Depth 2 items & tags
    assert "| `>>(FFFE,E000)` |  | " in md
    assert "| Item #2 |" in md
    assert "| `>>(0008,1150)` | `UI` |" in md
    assert "| `>>(0040,A043)` | `SQ` |" in md
    # Depth 3 tag
    assert "| `>>>(0008,0100)` | `SH` |" in md
    # Empty sequence
    assert "| `(0008,1032)` | `SQ` |" in md
    assert "*(0 items)*" in md


def test_dump_max_depth_cutoff():
    ds = _make_sample_dataset(with_sequences=True, with_private=False, with_pixel_data=False)
    md = dump_dataset_to_markdown(ds, max_depth=1)

    assert "`>(0008,1140)`" in md
    assert "*(max nesting depth 1 reached)*" in md
    assert "`>>(0008,1150)`" not in md


def test_dump_binary_vrs_never_emit_raw_bytes():
    ds = _make_sample_dataset(with_sequences=False, with_private=False, with_pixel_data=True)
    ds.add(DataElement(0x00290010, "LO", "BIN_TEST"))
    ds.add(DataElement(0x00291001, "OB", b"\xde\xad\xbe\xef" * 4))
    ds.add(DataElement(0x00291002, "UN", b"\x01\x02\x03\x04"))
    md = dump_dataset_to_markdown(ds)

    assert "| `(7FE0,0010)` | `OW` | 32 | `<binary, 32 bytes>` | Pixel Data |" in md
    assert "| `(0029,1001)` | `OB` | 16 | `<binary, 16 bytes>` |" in md
    assert "| `(0029,1002)` | `UN` | 4 | `<binary, 4 bytes>` |" in md
    assert "deadbeef" not in md.lower()


def test_dump_truncation_and_markdown_escaping():
    ds = _make_sample_dataset(with_sequences=False, with_private=False, with_pixel_data=False)
    ds.StudyDescription = "Line1|Pipe\nLine2\r\nLine3"
    ds.PatientComments = "A" * 80
    md = dump_dataset_to_markdown(ds, max_value_length=20)

    assert r"Line1\|Pipe<br>Line2" in md
    assert "A" * 17 + "..." in md
    assert "A" * 18 not in md
    # Every data row must have exactly 5 cells (escaped \| doesn't count as delimiter)
    for line in md.splitlines():
        if line.startswith("| `"):
            unescaped_pipes = line.replace(r"\|", "").count("|")
            assert unescaped_pipes == 6, f"Broken table row: {line}"


def test_dump_private_and_unknown_tags():
    ds = _make_sample_dataset(with_sequences=False, with_private=True, with_pixel_data=False)
    ds.add(DataElement(0x00130010, "LO", "PRIVATE_ONLY"))
    ds.add(DataElement(0x000800FF, "LO", "UNKNOWN_STD"))

    md_with = dump_dataset_to_markdown(ds, include_private=True)
    assert "`(0009,0010)`" in md_with
    assert "Private Creator" in md_with
    assert "[MY_VENDOR_CREATOR] Private tag data" in md_with
    assert "VendorNote" in md_with
    assert "Unknown Tag" in md_with

    md_without = dump_dataset_to_markdown(ds, include_private=False)
    assert "`(0009,0010)`" not in md_without
    assert "`(0009,1001)`" not in md_without
    assert "`(0008,0018)`" in md_without


def test_dump_implicit_vr_dataset():
    ds = _make_sample_dataset(implicit_vr=True, with_sequences=True, with_private=False, with_pixel_data=True)
    md = dump_dataset_to_markdown(ds)

    assert "`(0008,0018)`" in md
    assert "`(0008,1115)`" in md
    assert "`>(0008,1140)`" in md
    assert "`(7FE0,0010)`" in md
    assert "`<binary, 32 bytes>`" in md


def test_dump_real_mr_asset():
    assert SAMPLE_MR_PATH.exists(), f"Missing sample asset: {SAMPLE_MR_PATH}"
    raw_bytes = SAMPLE_MR_PATH.read_bytes()
    md = dump_dicom_bytes_to_markdown(raw_bytes)

    assert "### DICOM Dump: `2.25.10986282349447326157620829373816019196`" in md
    assert "`(0002,0010)`" in md
    assert "1.2.840.10008.1.2.4.90" in md  # JPEG 2000 Lossless
    assert "`(0008,1110)`" in md  # Referenced Study Sequence
    assert "`>(FFFE,E000)`" in md
    assert "`(7FE0,0010)`" in md
    assert "`<binary, undefined length>`" in md


def _build_test_app(user: dict, group_ctx: dict | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(dicom_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_group_context] = lambda: group_ctx
    return app


def test_api_dump_unauthenticated_returns_401():
    app = FastAPI()
    app.include_router(dicom_router, prefix="/api/v1")
    client = TestClient(app)
    res = client.get("/api/v1/dicom/instances/1.2.3.4/dump")
    assert res.status_code == 401


def test_api_dump_success_query_params_and_audit():
    ds = _make_sample_dataset(with_sequences=True, with_private=True, with_pixel_data=True)
    raw = _to_bytes(ds)
    sop_uid = str(ds.SOPInstanceUID)
    admin_user = {"id": "admin-1", "system_roles": ["PLATFORM_ADMIN"]}
    app = _build_test_app(admin_user)

    with (
        patch.object(
            dicomweb_service,
            "find_instance_storage_info",
            return_value={"sop_instance_uid": sop_uid, "storage_uri": f"file:///tmp/{sop_uid}.dcm"},
        ) as mock_find,
        patch.object(media_service, "read", new=AsyncMock(return_value=raw)),
        patch("gosmart_graphite.service.dicom_dump_service.record_audit") as mock_audit,
    ):
        client = TestClient(app)
        res = client.get(
            f"/api/v1/dicom/instances/{sop_uid}/dump",
            params={"include_private": "false", "include_file_meta": "false", "max_value_length": 64},
            headers={"X-Test-ID": "test_dump_unit"},
        )

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/markdown")
    assert f"### DICOM Dump: `{sop_uid}`" in res.text
    assert "`(0002,0010)`" not in res.text
    assert "`(0009,0010)`" not in res.text
    assert "`>(0008,1140)`" in res.text
    mock_find.assert_called_once_with(sop_uid, None, None, None)
    mock_audit.assert_called_once()
    audit_kwargs = mock_audit.call_args.kwargs
    assert audit_kwargs["action"] == AuditAction.DICOM_INSTANCE_DUMPED.value
    assert audit_kwargs["status_code"] == 200
    assert audit_kwargs["target_id"] == f"sop_instance:{sop_uid}"
    assert audit_kwargs["test_id"] == "test_dump_unit"


def test_api_dump_not_found_and_non_admin_rebac_scope():
    sop_uid = "2.25.999999999"
    regular_user = {"id": "user-1", "system_roles": ["USER"]}
    app = _build_test_app(regular_user)

    with (
        patch.object(
            group_service,
            "get_effective_accessible_groups",
            new=AsyncMock(return_value=[{"id": "grp-alpha"}]),
        ),
        patch.object(dicomweb_service, "find_instance_storage_info", return_value=None) as mock_find,
        patch("gosmart_graphite.service.dicom_dump_service.record_audit") as mock_audit,
    ):
        client = TestClient(app)
        res = client.get(f"/api/v1/dicom/instances/{sop_uid}/dump")

    assert res.status_code == 404
    mock_find.assert_called_once_with(sop_uid, None, None, ["grp-alpha"])
    mock_audit.assert_called_once()
    assert mock_audit.call_args.kwargs["status_code"] == 404
    assert mock_audit.call_args.kwargs["action"] == AuditAction.DICOM_INSTANCE_DUMPED.value


@pytest.mark.parametrize("bad_param", [{"max_value_length": 0}, {"max_value_length": 9999}, {"max_depth": 0}])
def test_api_dump_invalid_query_params_return_422(bad_param):
    admin_user = {"id": "admin-1", "system_roles": ["PLATFORM_ADMIN"]}
    app = _build_test_app(admin_user)
    client = TestClient(app)
    res = client.get("/api/v1/dicom/instances/1.2.3/dump", params=bad_param)
    assert res.status_code == 422


def test_dump_pydicom_sanity_matches_sop_uid():
    raw_bytes = SAMPLE_MR_PATH.read_bytes()
    ds = pydicom.dcmread(io.BytesIO(raw_bytes), stop_before_pixels=True)
    md = dump_dicom_bytes_to_markdown(raw_bytes)
    assert str(ds.SOPInstanceUID) in md
    assert str(ds.StudyInstanceUID) in md
    assert str(ds.SeriesInstanceUID) in md


def test_find_instance_storage_info_cloud_fallback_hit_and_miss():
    from gosmart_graphite.service.graph_service import graph_service

    sop_uid = "2.25.123456789"
    cloud_uri = f"s3://graphite-r2-us-1/{sop_uid}.dcm"

    with (
        patch.object(dicomweb_service.settings, "STORAGE_ROOT_URI", "s3://graphite-r2-us-1"),
        patch.object(graph_service, "get_instance_with_representations_sync", return_value=None),
        patch.object(media_service, "exists_sync", return_value=True) as mock_exists,
    ):
        found = dicomweb_service.find_instance_storage_info(sop_uid)

    assert found is not None
    assert found["storage_uri"] == cloud_uri
    mock_exists.assert_called_once_with(cloud_uri)

    with (
        patch.object(dicomweb_service.settings, "STORAGE_ROOT_URI", "s3://graphite-r2-us-1"),
        patch.object(graph_service, "get_instance_with_representations_sync", return_value=None),
        patch.object(media_service, "exists_sync", return_value=False) as mock_exists_miss,
    ):
        missing = dicomweb_service.find_instance_storage_info(sop_uid)

    assert missing is None
    mock_exists_miss.assert_called_once_with(cloud_uri)
