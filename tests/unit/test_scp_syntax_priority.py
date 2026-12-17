"""Unit tests for inbound SCP transfer syntax priority and outbound C-MOVE / Store SCU context ordering."""

from __future__ import annotations

import numpy as np
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import (
    JPEG2000,
    CTImageStorage,
    ExplicitVRLittleEndian,
    ImplicitVRLittleEndian,
    JPEG2000Lossless,
    JPEGBaseline8Bit,
    MRImageStorage,
    UltrasoundImageStorage,
    UltrasoundMultiFrameImageStorage,
    generate_uid,
)
from pynetdicom.presentation import build_context, negotiate_as_acceptor

from gosmart_graphite.actor.store_scu_actor import build_store_contexts
from gosmart_graphite.service.pynetdicom_service import PyNetDicomService


def test_inbound_scp_negotiates_jpeg2000_for_mr_and_jpeg_baseline_for_ultrasound():
    """Verify multi-syntax SCU proposals negotiate JPEG2000Lossless for MR/CT and JPEG Process 1 for US."""
    ac_contexts = PyNetDicomService.build_presentation_contexts(dicom_services=["*"], transfer_syntaxes=["*"])

    # SCU proposes uncompressed + compressed in a single presentation context (uncompressed listed first)
    rq_mr = build_context(
        MRImageStorage,
        [ImplicitVRLittleEndian, ExplicitVRLittleEndian, JPEG2000Lossless, JPEGBaseline8Bit],
    )
    rq_mr.context_id = 1
    rq_ct = build_context(
        CTImageStorage,
        [ExplicitVRLittleEndian, JPEG2000Lossless],
    )
    rq_ct.context_id = 3
    rq_us = build_context(
        UltrasoundImageStorage,
        [ImplicitVRLittleEndian, ExplicitVRLittleEndian, JPEG2000Lossless, JPEGBaseline8Bit],
    )
    rq_us.context_id = 5
    rq_us_mf = build_context(
        UltrasoundMultiFrameImageStorage,
        [ExplicitVRLittleEndian, JPEG2000Lossless, JPEGBaseline8Bit],
    )
    rq_us_mf.context_id = 7

    results, _ = negotiate_as_acceptor([rq_mr, rq_ct, rq_us, rq_us_mf], ac_contexts)
    by_sop = {str(cx.abstract_syntax): cx for cx in results}

    assert by_sop[str(MRImageStorage)].result == 0x00
    assert by_sop[str(MRImageStorage)].transfer_syntax[0] == JPEG2000Lossless

    assert by_sop[str(CTImageStorage)].result == 0x00
    assert by_sop[str(CTImageStorage)].transfer_syntax[0] == JPEG2000Lossless

    assert by_sop[str(UltrasoundImageStorage)].result == 0x00
    assert by_sop[str(UltrasoundImageStorage)].transfer_syntax[0] == JPEGBaseline8Bit

    assert by_sop[str(UltrasoundMultiFrameImageStorage)].result == 0x00
    assert by_sop[str(UltrasoundMultiFrameImageStorage)].transfer_syntax[0] == JPEGBaseline8Bit


def test_build_outbound_move_contexts_priority_order():
    matching = [
        {
            "sop_class_uid": str(MRImageStorage),
            "transfer_syntax_uid": str(ExplicitVRLittleEndian),
            "modality": "MR",
            "photometric_interpretation": "MONOCHROME2",
            "samples_per_pixel": 1,
            "bits_allocated": 16,
        },
        {
            "sop_class_uid": str(UltrasoundImageStorage),
            "transfer_syntax_uid": str(ExplicitVRLittleEndian),
            "modality": "US",
            "photometric_interpretation": "RGB",
            "samples_per_pixel": 3,
            "bits_allocated": 8,
        },
    ]

    contexts = PyNetDicomService.build_outbound_move_contexts(matching)
    mr_ts = [cx.transfer_syntax[0] for cx in contexts if str(cx.abstract_syntax) == str(MRImageStorage)]
    us_ts = [cx.transfer_syntax[0] for cx in contexts if str(cx.abstract_syntax) == str(UltrasoundImageStorage)]

    assert mr_ts == [JPEG2000Lossless, ExplicitVRLittleEndian, ImplicitVRLittleEndian]
    assert JPEG2000 not in mr_ts

    assert us_ts == [JPEGBaseline8Bit, ExplicitVRLittleEndian, ImplicitVRLittleEndian]
    assert JPEG2000Lossless not in us_ts


def test_build_store_contexts_priority_order():
    # Monochrome MR dataset
    fm_mr = FileMetaDataset()
    fm_mr.TransferSyntaxUID = ExplicitVRLittleEndian
    ds_mr = FileDataset("mr.dcm", {}, file_meta=fm_mr, preamble=b"\0" * 128)
    ds_mr.SOPClassUID = MRImageStorage
    ds_mr.SOPInstanceUID = generate_uid()
    ds_mr.Modality = "MR"
    ds_mr.PhotometricInterpretation = "MONOCHROME2"
    ds_mr.SamplesPerPixel = 1
    ds_mr.BitsAllocated = 16
    ds_mr.PixelData = np.zeros((8, 8), dtype=np.uint16).tobytes()

    # Color US dataset
    fm_us = FileMetaDataset()
    fm_us.TransferSyntaxUID = ExplicitVRLittleEndian
    ds_us = FileDataset("us.dcm", {}, file_meta=fm_us, preamble=b"\0" * 128)
    ds_us.SOPClassUID = UltrasoundImageStorage
    ds_us.SOPInstanceUID = generate_uid()
    ds_us.Modality = "US"
    ds_us.PhotometricInterpretation = "RGB"
    ds_us.SamplesPerPixel = 3
    ds_us.BitsAllocated = 8
    ds_us.PixelData = np.zeros((8, 8, 3), dtype=np.uint8).tobytes()

    contexts = build_store_contexts([ds_mr, ds_us])
    mr_ts = [cx.transfer_syntax[0] for cx in contexts if str(cx.abstract_syntax) == str(MRImageStorage)]
    us_ts = [cx.transfer_syntax[0] for cx in contexts if str(cx.abstract_syntax) == str(UltrasoundImageStorage)]

    assert mr_ts == [JPEG2000Lossless, ExplicitVRLittleEndian, ImplicitVRLittleEndian]
    assert us_ts == [JPEGBaseline8Bit, ExplicitVRLittleEndian, ImplicitVRLittleEndian]
