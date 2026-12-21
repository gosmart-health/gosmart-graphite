"""Unit tests for DicomTranscodeActor caching, :HAS_REPRESENTATION persistence, and request coalescing."""

from __future__ import annotations

import concurrent.futures
import time
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

import numpy as np
import pytest
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, JPEG2000Lossless, JPEGBaseline8Bit, MRImageStorage, generate_uid

from gosmart_graphite.actor.transcode_actor import (
    DicomTranscodeActor,
    request_render_wado_jpeg,
    request_transcode_dicom,
    stop_transcode_actor,
)
from gosmart_graphite.model.graph import HasRepresentationRelation
from gosmart_graphite.service.media_service import media_service
from gosmart_graphite.service.transcode_service import transcode_service


def _create_mono_file(tmp_path: Path) -> tuple[FileDataset, str]:
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = MRImageStorage
    fm.MediaStorageSOPInstanceUID = generate_uid()
    fm.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset("actor_mono.dcm", {}, file_meta=fm, preamble=b"\0" * 128)
    ds.PatientID = "PT-ACTOR-01"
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


@pytest.fixture(autouse=True)
def _cleanup_transcode_actor():
    yield
    stop_transcode_actor()


def test_transcode_actor_dicom_cache_miss_then_hit(tmp_path: Path):
    ds, primary_uri = _create_mono_file(tmp_path)
    saved_rels: Dict[str, HasRepresentationRelation] = {}

    wado_flags: list[bool] = []

    def _fake_get_cached(
        sop_uid: str, transform_key: str, *, include_wado_fields: bool = True
    ) -> Optional[Dict[str, Any]]:
        wado_flags.append(include_wado_fields)
        rel = saved_rels.get(transform_key)
        if not rel:
            return None
        return {
            "id": rel.id,
            "transform_key": rel.transform_key,
            "transfer_syntax_uid": rel.transfer_syntax_uid,
            "transfer_syntax_name": rel.transfer_syntax_name,
            "storage_uri": rel.storage_uri,
            "file_size_bytes": rel.file_size_bytes,
        }

    def _fake_save_rel(rel: HasRepresentationRelation) -> Dict[str, Any]:
        saved_rels[rel.transform_key] = rel
        return {"id": rel.id, "storage_uri": rel.storage_uri, "transform_key": rel.transform_key}

    with (
        patch("gosmart_graphite.actor.transcode_actor.graph_service.get_cached_representation_sync", _fake_get_cached),
        patch("gosmart_graphite.actor.transcode_actor.graph_service.save_representation_sync", _fake_save_rel),
        patch("gosmart_graphite.actor.transcode_actor.record_audit"),
        patch.object(transcode_service, "transcode_dataset", wraps=transcode_service.transcode_dataset) as spy_tc,
    ):
        # 1st request: cache miss -> transcodes, persists file, saves :HAS_REPRESENTATION
        res1 = request_transcode_dicom(
            {
                "sop_instance_uid": str(ds.SOPInstanceUID),
                "target_transfer_syntax_uid": str(JPEG2000Lossless),
                "storage_uri": primary_uri,
                "series_node_id": "series-node-1",
                "instance_node_id": "inst-node-1",
                "test_id": "test_transcode_actor_cache",
            }
        )
        assert res1["success"] is True
        assert res1["cached"] is False
        assert res1["dataset"].file_meta.TransferSyntaxUID == JPEG2000Lossless
        assert spy_tc.call_count == 1
        assert wado_flags == [False]
        assert len(saved_rels) == 1

        rel = next(iter(saved_rels.values()))
        assert rel.representation_kind == "DICOM_PART10"
        assert rel.transfer_syntax_uid == str(JPEG2000Lossless)
        assert rel.transfer_syntax_name == "JPEG 2000 Image Compression (Lossless Only)"
        assert rel.test_id == "test_transcode_actor_cache"
        assert media_service.exists_sync(rel.storage_uri)

        # 2nd request: cache hit -> zero re-transcoding!
        res2 = request_transcode_dicom(
            {
                "sop_instance_uid": str(ds.SOPInstanceUID),
                "target_transfer_syntax_uid": str(JPEG2000Lossless),
                "storage_uri": primary_uri,
                "series_node_id": "series-node-1",
                "instance_node_id": "inst-node-1",
            }
        )
        assert res2["success"] is True
        assert res2["cached"] is True
        assert res2["dataset"].file_meta.TransferSyntaxUID == JPEG2000Lossless
        assert spy_tc.call_count == 1  # Not called again!


def test_transcode_actor_wado_jpeg_cache_miss_then_hit(tmp_path: Path):
    ds, primary_uri = _create_mono_file(tmp_path)
    saved_rels: Dict[str, HasRepresentationRelation] = {}

    def _fake_get_cached(sop_uid: str, transform_key: str) -> Optional[Dict[str, Any]]:
        rel = saved_rels.get(transform_key)
        if not rel:
            return None
        return {"id": rel.id, "storage_uri": rel.storage_uri, "transform_key": rel.transform_key}

    def _fake_save_rel(rel: HasRepresentationRelation) -> Dict[str, Any]:
        saved_rels[rel.transform_key] = rel
        return {"id": rel.id, "storage_uri": rel.storage_uri, "transform_key": rel.transform_key}

    with (
        patch("gosmart_graphite.actor.transcode_actor.graph_service.get_cached_representation_sync", _fake_get_cached),
        patch("gosmart_graphite.actor.transcode_actor.graph_service.save_representation_sync", _fake_save_rel),
        patch.object(
            transcode_service, "render_wado_jpeg_frame", wraps=transcode_service.render_wado_jpeg_frame
        ) as spy_render,
    ):
        req = {
            "sop_instance_uid": str(ds.SOPInstanceUID),
            "storage_uri": primary_uri,
            "series_node_id": "series-node-wado",
            "instance_node_id": "inst-node-wado",
            "frame": 1,
            "quality": 85,
            "rows": 16,
            "columns": 16,
            "window_center": 500.0,
            "window_width": 800.0,
            "window_shape": "LINEAR",
            "test_id": "test_wado_cache",
        }
        res1 = request_render_wado_jpeg(req)
        assert res1["success"] is True
        assert res1["cached"] is False
        assert res1["jpeg_bytes"].startswith(b"\xff\xd8")
        assert spy_render.call_count == 1

        rel = next(iter(saved_rels.values()))
        assert rel.representation_kind == "WADO_RENDERED"
        assert rel.transfer_syntax_uid == str(JPEGBaseline8Bit)
        assert rel.transfer_syntax_name == "JPEG Baseline (Process 1)"
        assert rel.wado_frame == 1
        assert rel.wado_quality == 85
        assert rel.wado_rows == 16
        assert rel.wado_columns == 16
        assert rel.wado_window_center == 500.0
        assert rel.wado_window_width == 800.0
        assert rel.wado_window_shape == "LINEAR"

        # Repeat request -> cache hit without re-rendering
        res2 = request_render_wado_jpeg(req)
        assert res2["success"] is True
        assert res2["cached"] is True
        assert res2["jpeg_bytes"] == res1["jpeg_bytes"]
        assert spy_render.call_count == 1


def test_transcode_actor_coalesces_concurrent_identical_requests(tmp_path: Path):
    ds, primary_uri = _create_mono_file(tmp_path)
    real_transcode = transcode_service.transcode_dataset
    call_count = 0

    def _slow_transcode(*args: Any, **kwargs: Any):
        nonlocal call_count
        call_count += 1
        time.sleep(0.15)
        return real_transcode(*args, **kwargs)

    actor = DicomTranscodeActor.start(pool_size=4)
    try:
        with (
            patch(
                "gosmart_graphite.actor.transcode_actor.graph_service.get_cached_representation_sync", return_value=None
            ),
            patch("gosmart_graphite.actor.transcode_actor.graph_service.save_representation_sync", return_value={}),
            patch("gosmart_graphite.actor.transcode_actor.record_audit"),
            patch.object(transcode_service, "transcode_dataset", side_effect=_slow_transcode),
            patch("gosmart_graphite.actor.transcode_actor.get_transcode_actor", return_value=actor),
        ):
            payload = {
                "sop_instance_uid": str(ds.SOPInstanceUID),
                "target_transfer_syntax_uid": str(JPEG2000Lossless),
                "storage_uri": primary_uri,
                "series_node_id": "se-coalesce",
                "instance_node_id": "i-coalesce",
            }
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(request_transcode_dicom, payload) for _ in range(4)]
                results = [f.result(timeout=10.0) for f in futs]

            assert all(r["success"] for r in results)
            assert call_count == 1
    finally:
        actor.stop()
