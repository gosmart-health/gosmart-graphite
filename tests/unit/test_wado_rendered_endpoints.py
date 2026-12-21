"""Unit tests for WADO-RS /rendered JPEG endpoints, Accept negotiation, WADO-URI JPEG, and storage URI fix."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

import numpy as np
import pydicom
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import (
    ExplicitVRLittleEndian,
    JPEG2000Lossless,
    MRImageStorage,
    UltrasoundMultiFrameImageStorage,
    generate_uid,
)

from gosmart_graphite.actor.transcode_actor import stop_transcode_actor
from gosmart_graphite.api.v1.endpoints.dicomweb import router as dicomweb_router
from gosmart_graphite.core.auth_dependency import get_current_group_context, get_current_user
from gosmart_graphite.model.graph import HasRepresentationRelation
from gosmart_graphite.service.media_service import media_service


@pytest.fixture
def client():
    test_app = FastAPI()
    test_app.include_router(dicomweb_router)
    test_app.dependency_overrides[get_current_user] = lambda: {
        "id": "usr_test_wado_admin",
        "primary_email": "wado@gosmart.health",
        "system_roles": ["PLATFORM_ADMIN"],
        "is_active": True,
    }
    test_app.dependency_overrides[get_current_group_context] = lambda: None
    with TestClient(test_app) as c:
        yield c
    test_app.dependency_overrides.clear()
    stop_transcode_actor()


def _seed_multiframe_us(tmp_path: Path) -> tuple[FileDataset, str]:
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = UltrasoundMultiFrameImageStorage
    fm.MediaStorageSOPInstanceUID = generate_uid()
    fm.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset("us_mf.dcm", {}, file_meta=fm, preamble=b"\0" * 128)
    ds.PatientID = "WADO-US-01"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
    ds.SOPClassUID = UltrasoundMultiFrameImageStorage
    ds.Modality = "US"
    ds.PhotometricInterpretation = "RGB"
    ds.SamplesPerPixel = 3
    ds.PlanarConfiguration = 0
    ds.Rows = 32
    ds.Columns = 48
    ds.BitsAllocated = 8
    ds.BitsStored = 8
    ds.HighBit = 7
    ds.PixelRepresentation = 0
    ds.NumberOfFrames = 2
    arr = np.full((2, 32, 48, 3), 120, dtype=np.uint8)
    ds.PixelData = arr.tobytes()

    uri = f"file://{(tmp_path / f'{ds.SOPInstanceUID}.dcm').as_posix()}"
    media_service.write_dicom_sync(uri, ds)
    return ds, uri


def _seed_mono_mr(tmp_path: Path) -> tuple[FileDataset, str]:
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = MRImageStorage
    fm.MediaStorageSOPInstanceUID = generate_uid()
    fm.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset("mr_wado.dcm", {}, file_meta=fm, preamble=b"\0" * 128)
    ds.PatientID = "WADO-MR-01"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
    ds.SOPClassUID = MRImageStorage
    ds.Modality = "MR"
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.SamplesPerPixel = 1
    ds.Rows = 32
    ds.Columns = 32
    ds.BitsAllocated = 16
    ds.BitsStored = 12
    ds.HighBit = 11
    ds.PixelRepresentation = 0
    ds.PixelData = np.arange(32 * 32, dtype=np.uint16).tobytes()

    uri = f"file://{(tmp_path / f'{ds.SOPInstanceUID}.dcm').as_posix()}"
    media_service.write_dicom_sync(uri, ds)
    return ds, uri


def test_wado_rs_rendered_instance_frames_accept_and_wado_uri(client: TestClient, tmp_path: Path):
    ds, uri = _seed_multiframe_us(tmp_path)
    saved_reps: Dict[str, Dict[str, Any]] = {}

    def _fake_get_instance_with_reps(sop_uid: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        if sop_uid != str(ds.SOPInstanceUID):
            return None
        return {
            "study_instance_uid": str(ds.StudyInstanceUID),
            "series_node_id": "se-wado-1",
            "series_instance_uid": str(ds.SeriesInstanceUID),
            "modality": "US",
            "instance_node_id": "i-wado-1",
            "sop_instance_uid": str(ds.SOPInstanceUID),
            "sop_class_uid": str(ds.SOPClassUID),
            "transfer_syntax_uid": str(ExplicitVRLittleEndian),
            "storage_uri": uri,
            "cached_representations": list(saved_reps.values()),
        }

    def _fake_get_cached(sop_uid: str, transform_key: str) -> Optional[Dict[str, Any]]:
        return saved_reps.get(transform_key)

    def _fake_save_rel(rel: HasRepresentationRelation) -> Dict[str, Any]:
        entry = rel.model_dump()
        saved_reps[rel.transform_key] = entry
        return {"id": rel.id, "storage_uri": rel.storage_uri, "transform_key": rel.transform_key}

    with (
        patch(
            "gosmart_graphite.service.dicomweb_service.graph_service.get_instance_with_representations_sync",
            side_effect=_fake_get_instance_with_reps,
        ),
        patch(
            "gosmart_graphite.actor.transcode_actor.graph_service.get_cached_representation_sync",
            side_effect=_fake_get_cached,
        ),
        patch(
            "gosmart_graphite.actor.transcode_actor.graph_service.save_representation_sync",
            side_effect=_fake_save_rel,
        ),
        patch("gosmart_graphite.service.dicomweb_service.record_audit"),
        patch("gosmart_graphite.actor.transcode_actor.record_audit"),
    ):
        study = str(ds.StudyInstanceUID)
        series = str(ds.SeriesInstanceUID)
        sop = str(ds.SOPInstanceUID)

        # 1. Standard WADO-RS Part-10 retrieval (also verifies parsed.raw_path bug fix!)
        res_dcm = client.get(f"/dicomweb/studies/{study}/series/{series}/instances/{sop}")
        assert res_dcm.status_code == 200
        assert res_dcm.headers["content-type"] == "application/dicom"
        loaded = pydicom.dcmread(io.BytesIO(res_dcm.content))
        assert str(loaded.SOPInstanceUID) == sop

        # 2. WADO-RS /rendered with resize + quality
        res_jpg = client.get(
            f"/dicomweb/studies/{study}/series/{series}/instances/{sop}/rendered?quality=80&rows=16&columns=24"
        )
        assert res_jpg.status_code == 200
        assert res_jpg.headers["content-type"] == "image/jpeg"
        img = Image.open(io.BytesIO(res_jpg.content))
        assert img.format == "JPEG"
        assert img.size == (24, 16)
        assert len(saved_reps) == 1

        # Repeat request hits cache
        res_jpg_2 = client.get(
            f"/dicomweb/studies/{study}/series/{series}/instances/{sop}/rendered?quality=80&rows=16&columns=24"
        )
        assert res_jpg_2.status_code == 200
        assert res_jpg_2.content == res_jpg.content

        # 3. WADO-RS /frames/1,2/rendered -> multipart/related image/jpeg
        res_frames = client.get(f"/dicomweb/studies/{study}/series/{series}/instances/{sop}/frames/1,2/rendered")
        assert res_frames.status_code == 200
        assert "multipart/related" in res_frames.headers["content-type"]
        assert b"Content-Type: image/jpeg" in res_frames.content

        # 4. Accept: image/jpeg content negotiation on instance endpoint
        res_accept = client.get(
            f"/dicomweb/studies/{study}/series/{series}/instances/{sop}",
            headers={"Accept": "image/jpeg"},
        )
        assert res_accept.status_code == 200
        assert res_accept.headers["content-type"] == "image/jpeg"

        # 5. Legacy WADO-URI with contentType=image/jpeg
        res_wado_uri = client.get(
            f"/dicomweb/wado?requestType=WADO&studyUID={study}&seriesUID={series}&objectUID={sop}"
            "&contentType=image/jpeg&frameNumber=2&imageQuality=85&rows=16&columns=24"
        )
        assert res_wado_uri.status_code == 200
        assert res_wado_uri.headers["content-type"] == "image/jpeg"


def test_wado_rs_accept_transfer_syntax_jpeg2000_lossless(client: TestClient, tmp_path: Path):
    ds, uri = _seed_mono_mr(tmp_path)
    saved_reps: Dict[str, Dict[str, Any]] = {}

    def _fake_get_instance_with_reps(sop_uid: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        if sop_uid != str(ds.SOPInstanceUID):
            return None
        return {
            "study_instance_uid": str(ds.StudyInstanceUID),
            "series_node_id": "se-mr-1",
            "series_instance_uid": str(ds.SeriesInstanceUID),
            "modality": "MR",
            "instance_node_id": "i-mr-1",
            "sop_instance_uid": str(ds.SOPInstanceUID),
            "sop_class_uid": str(ds.SOPClassUID),
            "transfer_syntax_uid": str(ExplicitVRLittleEndian),
            "storage_uri": uri,
            "cached_representations": list(saved_reps.values()),
        }

    def _fake_save_rel(rel: HasRepresentationRelation) -> Dict[str, Any]:
        saved_reps[rel.transform_key] = rel.model_dump()
        return {"id": rel.id, "storage_uri": rel.storage_uri, "transform_key": rel.transform_key}

    with (
        patch(
            "gosmart_graphite.service.dicomweb_service.graph_service.get_instance_with_representations_sync",
            side_effect=_fake_get_instance_with_reps,
        ),
        patch(
            "gosmart_graphite.actor.transcode_actor.graph_service.get_cached_representation_sync",
            side_effect=lambda sop, tk, **_kwargs: saved_reps.get(tk),
        ),
        patch(
            "gosmart_graphite.actor.transcode_actor.graph_service.save_representation_sync",
            side_effect=_fake_save_rel,
        ),
        patch("gosmart_graphite.service.dicomweb_service.record_audit"),
        patch("gosmart_graphite.actor.transcode_actor.record_audit"),
    ):
        res = client.get(
            f"/dicomweb/studies/{ds.StudyInstanceUID}/series/{ds.SeriesInstanceUID}/instances/{ds.SOPInstanceUID}",
            headers={"Accept": f"application/dicom; transfer-syntax={JPEG2000Lossless}"},
        )
        assert res.status_code == 200
        assert res.headers["content-type"] == "application/dicom"
        out_ds = pydicom.dcmread(io.BytesIO(res.content))
        assert out_ds.file_meta.TransferSyntaxUID == JPEG2000Lossless
        assert np.array_equal(out_ds.pixel_array, ds.pixel_array)
