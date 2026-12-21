"""Wire-level local loopback tests for C-MOVE transfer syntax negotiation, transcoding, and caching."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import numpy as np
import pytest
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.uid import (
    ExplicitVRLittleEndian,
    JPEG2000Lossless,
    JPEGBaseline8Bit,
    MRImageStorage,
    UltrasoundImageStorage,
    generate_uid,
)
from pynetdicom import AE, evt
from pynetdicom.sop_class import StudyRootQueryRetrieveInformationModelMove

from gosmart_graphite.actor.transcode_actor import stop_transcode_actor
from gosmart_graphite.core.config import get_settings
from gosmart_graphite.model.graph import HasRepresentationRelation
from gosmart_graphite.service.media_service import media_service
from gosmart_graphite.service.pynetdicom_service import PyNetDicomService


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_mono_mr(tmp_path: Path) -> tuple[FileDataset, str]:
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = MRImageStorage
    fm.MediaStorageSOPInstanceUID = generate_uid()
    fm.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset("loop_mr.dcm", {}, file_meta=fm, preamble=b"\0" * 128)
    ds.PatientID = "LOOP-MR-01"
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


def _make_color_us(tmp_path: Path) -> tuple[FileDataset, str]:
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = UltrasoundImageStorage
    fm.MediaStorageSOPInstanceUID = generate_uid()
    fm.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset("loop_us.dcm", {}, file_meta=fm, preamble=b"\0" * 128)
    ds.PatientID = "LOOP-US-01"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
    ds.SOPClassUID = UltrasoundImageStorage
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
    rng = np.random.default_rng(7)
    ds.PixelData = rng.integers(0, 256, size=(32, 48, 3), dtype=np.uint8).tobytes()

    uri = f"file://{(tmp_path / f'{ds.SOPInstanceUID}.dcm').as_posix()}"
    media_service.write_dicom_sync(uri, ds)
    return ds, uri


@pytest.fixture(autouse=True)
def _stop_actors():
    yield
    stop_transcode_actor()


def test_c_move_loopback_monochrome_transcodes_to_jpeg2000_lossless_and_caches(tmp_path: Path):
    ds, uri = _make_mono_mr(tmp_path)
    orig_pixels = ds.pixel_array.copy()
    saved_reps: Dict[str, HasRepresentationRelation] = {}

    received: List[tuple[Any, Dataset]] = []

    def handle_dest_store(event):
        rx = event.dataset
        rx.file_meta = event.file_meta
        received.append((event.context.transfer_syntax, rx))
        return 0x0000

    dest_ae = AE(ae_title="DEST_J2K")
    dest_ae.add_supported_context(MRImageStorage, [JPEG2000Lossless, ExplicitVRLittleEndian])
    dest_server = dest_ae.start_server(
        ("127.0.0.1", 0), block=False, evt_handlers=[(evt.EVT_C_STORE, handle_dest_store)]
    )
    dest_port = dest_server.server_address[1]

    scp_port = _free_port()
    service = PyNetDicomService(settings=get_settings())
    inst = service.start_scp_for_config(
        {
            "id": f"scp_loop_mr_{scp_port}",
            "ae_title": "GOSMART_LOOP",
            "roles": ["SCP"],
            "host": "127.0.0.1",
            "port": scp_port,
            "is_local": True,
            "dicom_services": ["*"],
            "transfer_syntaxes": ["*"],
        }
    )
    assert inst is not None and inst.status == "RUNNING"

    def _find_instances(**kwargs: Any) -> List[Dict[str, Any]]:
        return [
            {
                "series_node_id": "se-loop-mr",
                "series_instance_uid": str(ds.SeriesInstanceUID),
                "modality": "MR",
                "instance_node_id": "i-loop-mr",
                "sop_instance_uid": str(ds.SOPInstanceUID),
                "sop_class_uid": str(MRImageStorage),
                "transfer_syntax_uid": str(ExplicitVRLittleEndian),
                "storage_uri": uri,
                "photometric_interpretation": "MONOCHROME2",
                "samples_per_pixel": 1,
                "bits_allocated": 16,
                "cached_representations": [r.model_dump() for r in saved_reps.values()],
            }
        ]

    def _save_rep(rel: HasRepresentationRelation) -> Dict[str, Any]:
        saved_reps[rel.transform_key] = rel
        return {"id": rel.id, "storage_uri": rel.storage_uri}

    try:
        with (
            patch(
                "gosmart_graphite.service.pynetdicom_service.graph_service.find_destination_ae_sync",
                return_value={"host": "127.0.0.1", "port": dest_port, "ae_title": "DEST_J2K"},
            ),
            patch(
                "gosmart_graphite.service.pynetdicom_service.graph_service.find_instances_for_retrieve_sync",
                side_effect=_find_instances,
            ),
            patch(
                "gosmart_graphite.actor.transcode_actor.graph_service.get_cached_representation_sync",
                side_effect=lambda sop, tk, **_kwargs: saved_reps[tk].model_dump() if tk in saved_reps else None,
            ),
            patch(
                "gosmart_graphite.actor.transcode_actor.graph_service.save_representation_sync",
                side_effect=_save_rep,
            ),
            patch("gosmart_graphite.service.pynetdicom_service.record_audit"),
            patch("gosmart_graphite.actor.transcode_actor.record_audit"),
        ):
            move_ae = AE(ae_title="TEST_MOVE_SCU")
            move_ae.add_requested_context(StudyRootQueryRetrieveInformationModelMove)
            assoc = move_ae.associate("127.0.0.1", scp_port, ae_title="GOSMART_LOOP")
            assert assoc.is_established

            q = Dataset()
            q.QueryRetrieveLevel = "STUDY"
            q.StudyInstanceUID = ds.StudyInstanceUID

            responses = list(assoc.send_c_move(q, "DEST_J2K", StudyRootQueryRetrieveInformationModelMove))
            assoc.release()

            assert responses[-1][0].Status == 0x0000
            assert len(received) == 1
            assert received[0][0] == JPEG2000Lossless
            assert np.array_equal(received[0][1].pixel_array, orig_pixels)
            assert len(saved_reps) == 1
            rep = next(iter(saved_reps.values()))
            assert rep.transfer_syntax_uid == str(JPEG2000Lossless)
            assert rep.transfer_syntax_name == "JPEG 2000 Image Compression (Lossless Only)"
    finally:
        service.stop_all()
        dest_server.shutdown()


def test_c_move_loopback_color_us_picks_jpeg_process1_over_jpeg2000(tmp_path: Path):
    ds, uri = _make_color_us(tmp_path)
    saved_reps: Dict[str, HasRepresentationRelation] = {}
    received: List[tuple[Any, Dataset]] = []

    def handle_dest_store(event):
        rx = event.dataset
        rx.file_meta = event.file_meta
        received.append((event.context.transfer_syntax, rx))
        return 0x0000

    # Peer supports BOTH JPEG 2000 Lossless and JPEG Baseline Process 1 -> Color US MUST pick JPEG Process 1!
    dest_ae = AE(ae_title="DEST_US")
    dest_ae.add_supported_context(
        UltrasoundImageStorage,
        [JPEG2000Lossless, JPEGBaseline8Bit, ExplicitVRLittleEndian],
    )
    dest_server = dest_ae.start_server(
        ("127.0.0.1", 0), block=False, evt_handlers=[(evt.EVT_C_STORE, handle_dest_store)]
    )
    dest_port = dest_server.server_address[1]

    scp_port = _free_port()
    service = PyNetDicomService(settings=get_settings())
    inst = service.start_scp_for_config(
        {
            "id": f"scp_loop_us_{scp_port}",
            "ae_title": "GOSMART_LOOP_US",
            "roles": ["SCP"],
            "host": "127.0.0.1",
            "port": scp_port,
            "is_local": True,
            "dicom_services": ["*"],
            "transfer_syntaxes": ["*"],
        }
    )
    assert inst is not None and inst.status == "RUNNING"

    def _find_instances(**kwargs: Any) -> List[Dict[str, Any]]:
        return [
            {
                "series_node_id": "se-loop-us",
                "series_instance_uid": str(ds.SeriesInstanceUID),
                "modality": "US",
                "instance_node_id": "i-loop-us",
                "sop_instance_uid": str(ds.SOPInstanceUID),
                "sop_class_uid": str(UltrasoundImageStorage),
                "transfer_syntax_uid": str(ExplicitVRLittleEndian),
                "storage_uri": uri,
                "photometric_interpretation": "RGB",
                "samples_per_pixel": 3,
                "bits_allocated": 8,
                "cached_representations": [r.model_dump() for r in saved_reps.values()],
            }
        ]

    def _save_rep(rel: HasRepresentationRelation) -> Dict[str, Any]:
        saved_reps[rel.transform_key] = rel
        return {"id": rel.id, "storage_uri": rel.storage_uri}

    try:
        with (
            patch(
                "gosmart_graphite.service.pynetdicom_service.graph_service.find_destination_ae_sync",
                return_value={"host": "127.0.0.1", "port": dest_port, "ae_title": "DEST_US"},
            ),
            patch(
                "gosmart_graphite.service.pynetdicom_service.graph_service.find_instances_for_retrieve_sync",
                side_effect=_find_instances,
            ),
            patch(
                "gosmart_graphite.actor.transcode_actor.graph_service.get_cached_representation_sync",
                side_effect=lambda sop, tk, **_kwargs: saved_reps[tk].model_dump() if tk in saved_reps else None,
            ),
            patch(
                "gosmart_graphite.actor.transcode_actor.graph_service.save_representation_sync",
                side_effect=_save_rep,
            ),
            patch("gosmart_graphite.service.pynetdicom_service.record_audit"),
            patch("gosmart_graphite.actor.transcode_actor.record_audit"),
        ):
            move_ae = AE(ae_title="TEST_MOVE_SCU")
            move_ae.add_requested_context(StudyRootQueryRetrieveInformationModelMove)
            assoc = move_ae.associate("127.0.0.1", scp_port, ae_title="GOSMART_LOOP_US")
            assert assoc.is_established

            q = Dataset()
            q.QueryRetrieveLevel = "STUDY"
            q.StudyInstanceUID = ds.StudyInstanceUID

            responses = list(assoc.send_c_move(q, "DEST_US", StudyRootQueryRetrieveInformationModelMove))
            assoc.release()

            assert responses[-1][0].Status == 0x0000
            assert len(received) == 1
            assert received[0][0] == JPEGBaseline8Bit
            assert received[0][1].PhotometricInterpretation == "YBR_FULL_422"
            assert len(saved_reps) == 1
            rep = next(iter(saved_reps.values()))
            assert rep.transfer_syntax_uid == str(JPEGBaseline8Bit)
            assert rep.transfer_syntax_name == "JPEG Baseline (Process 1)"
    finally:
        service.stop_all()
        dest_server.shutdown()
