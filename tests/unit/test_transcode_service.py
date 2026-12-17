"""Unit tests for TranscodeService classification, syntax selection, transcoding, and WADO JPEG rendering."""

from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import (
    JPEG2000,
    UID,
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
from pynetdicom.presentation import build_context

from gosmart_graphite.service.transcode_service import (
    build_dicom_transform_key,
    build_wado_transform_key,
    classify_dataset,
    classify_image_category,
    get_transfer_syntax_name,
    preferred_transfer_syntaxes_for_category,
    select_negotiated_transfer_syntax,
    transcode_service,
)


def _make_monochrome_dataset(
    modality: str = "MR",
    sop_class: UID = MRImageStorage,
    bits: int = 16,
    signed: bool = False,
    photometric: str = "MONOCHROME2",
    rows: int = 64,
    cols: int = 64,
) -> FileDataset:
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = sop_class
    fm.MediaStorageSOPInstanceUID = generate_uid()
    fm.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset("mono.dcm", {}, file_meta=fm, preamble=b"\0" * 128)
    ds.PatientID = "PT-MONO-01"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
    ds.SOPClassUID = sop_class
    ds.Modality = modality
    ds.PhotometricInterpretation = photometric
    ds.SamplesPerPixel = 1
    ds.Rows = rows
    ds.Columns = cols
    ds.BitsAllocated = bits
    ds.BitsStored = 12 if bits == 16 else 8
    ds.HighBit = ds.BitsStored - 1
    ds.PixelRepresentation = 1 if signed else 0

    if bits == 16:
        dtype = np.int16 if signed else np.uint16
        arr = np.linspace(-500 if signed else 0, 2000, rows * cols, dtype=dtype).reshape((rows, cols))
    else:
        arr = np.linspace(0, 255, rows * cols, dtype=np.uint8).reshape((rows, cols))
    ds.PixelData = arr.tobytes()
    return ds


def _make_color_us_dataset(
    num_frames: int = 1,
    rows: int = 48,
    cols: int = 64,
) -> FileDataset:
    sop_class = UltrasoundMultiFrameImageStorage if num_frames > 1 else UltrasoundImageStorage
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = sop_class
    fm.MediaStorageSOPInstanceUID = generate_uid()
    fm.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset("us_color.dcm", {}, file_meta=fm, preamble=b"\0" * 128)
    ds.PatientID = "PT-US-01"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
    ds.SOPClassUID = sop_class
    ds.Modality = "US"
    ds.PhotometricInterpretation = "RGB"
    ds.SamplesPerPixel = 3
    ds.PlanarConfiguration = 0
    ds.Rows = rows
    ds.Columns = cols
    ds.BitsAllocated = 8
    ds.BitsStored = 8
    ds.HighBit = 7
    ds.PixelRepresentation = 0

    rng = np.random.default_rng(42)
    if num_frames > 1:
        ds.NumberOfFrames = num_frames
        arr = rng.integers(0, 256, size=(num_frames, rows, cols, 3), dtype=np.uint8)
    else:
        arr = rng.integers(0, 256, size=(rows, cols, 3), dtype=np.uint8)
    ds.PixelData = arr.tobytes()
    return ds


def test_classification_and_preferred_syntaxes():
    assert classify_image_category("MR", str(MRImageStorage), "MONOCHROME2", 1, 16) == "MONOCHROME"
    assert classify_image_category("CT", str(CTImageStorage), "MONOCHROME1", 1, 16) == "MONOCHROME"
    assert classify_image_category("US", str(UltrasoundImageStorage), "MONOCHROME2", 1, 8) == "MONOCHROME"
    assert classify_image_category("US", str(UltrasoundImageStorage), "RGB", 3, 8) == "COLOR_US"
    assert classify_image_category("US", str(UltrasoundMultiFrameImageStorage), "YBR_FULL_422", 3, 8) == "COLOR_US"
    assert classify_image_category("US", str(UltrasoundImageStorage), "PALETTE COLOR", 1, 8) == "COLOR_US"
    assert classify_image_category("SR", "1.2.840.10008.5.1.4.1.1.88.33", None, None, None, has_pixels=False) == "OTHER"

    mono_prefs = preferred_transfer_syntaxes_for_category("MONOCHROME", str(ExplicitVRLittleEndian))
    assert mono_prefs == [JPEG2000Lossless, ExplicitVRLittleEndian, ImplicitVRLittleEndian]
    assert JPEG2000 not in mono_prefs  # Strictly lossless only; never lossy .91

    us_prefs = preferred_transfer_syntaxes_for_category("COLOR_US", str(ExplicitVRLittleEndian))
    assert us_prefs == [JPEGBaseline8Bit, ExplicitVRLittleEndian, ImplicitVRLittleEndian]
    assert JPEG2000Lossless not in us_prefs  # Never propose JPEG 2000 for Color US


def test_select_negotiated_transfer_syntax_respects_priority_and_no_lossy_j2k():
    # Monochrome: peer accepts both JPEG2000Lossless and ExplicitVRLittleEndian -> picks JPEG2000Lossless
    accepted_j2k = [
        build_context(MRImageStorage, [ExplicitVRLittleEndian]),
        build_context(MRImageStorage, [JPEG2000Lossless]),
    ]
    mono_prefs = preferred_transfer_syntaxes_for_category("MONOCHROME", str(ExplicitVRLittleEndian))
    assert select_negotiated_transfer_syntax(accepted_j2k, str(MRImageStorage), mono_prefs) == JPEG2000Lossless

    # Monochrome: peer accepts only JPEG2000 (lossy .91) and ExplicitVRLittleEndian -> picks ExplicitVRLittleEndian
    accepted_lossy_only = [
        build_context(MRImageStorage, [JPEG2000]),
        build_context(MRImageStorage, [ExplicitVRLittleEndian]),
    ]
    assert (
        select_negotiated_transfer_syntax(accepted_lossy_only, str(MRImageStorage), mono_prefs)
        == ExplicitVRLittleEndian
    )

    # Color US: peer accepts both JPEG2000Lossless and JPEGBaseline8Bit -> picks JPEGBaseline8Bit
    accepted_us = [
        build_context(UltrasoundImageStorage, [JPEG2000Lossless]),
        build_context(UltrasoundImageStorage, [JPEGBaseline8Bit]),
        build_context(UltrasoundImageStorage, [ExplicitVRLittleEndian]),
    ]
    us_prefs = preferred_transfer_syntaxes_for_category("COLOR_US", str(ExplicitVRLittleEndian))
    assert select_negotiated_transfer_syntax(accepted_us, str(UltrasoundImageStorage), us_prefs) == JPEGBaseline8Bit


@pytest.mark.parametrize("signed", [False, True])
def test_monochrome_jpeg2000_lossless_roundtrip(signed: bool):
    ds = _make_monochrome_dataset(bits=16, signed=signed)
    assert classify_dataset(ds) == "MONOCHROME"
    orig_pixels = ds.pixel_array.copy()

    j2k_ds = transcode_service.transcode_dataset(ds, JPEG2000Lossless)
    assert j2k_ds.file_meta.TransferSyntaxUID == JPEG2000Lossless
    # Original dataset must remain untouched
    assert ds.file_meta.TransferSyntaxUID == ExplicitVRLittleEndian
    assert np.array_equal(j2k_ds.pixel_array, orig_pixels)

    # Roundtrip back to Explicit VR Little Endian must be bit-exact lossless
    uncomp_ds = transcode_service.transcode_dataset(j2k_ds, ExplicitVRLittleEndian)
    assert uncomp_ds.file_meta.TransferSyntaxUID == ExplicitVRLittleEndian
    assert np.array_equal(uncomp_ds.pixel_array, orig_pixels)


@pytest.mark.parametrize("num_frames", [1, 3])
def test_color_ultrasound_jpeg_baseline_process1_transcoding(num_frames: int):
    ds = _make_color_us_dataset(num_frames=num_frames)
    assert classify_dataset(ds) == "COLOR_US"

    jpg_ds = transcode_service.transcode_dataset(ds, JPEGBaseline8Bit, jpeg_quality=92)
    assert jpg_ds.file_meta.TransferSyntaxUID == JPEGBaseline8Bit
    assert jpg_ds.PhotometricInterpretation == "YBR_FULL_422"
    assert jpg_ds.LossyImageCompression == "01"
    assert jpg_ds.LossyImageCompressionMethod == "ISO_10918_1"
    assert jpg_ds["PixelData"].VR == "OB"
    assert jpg_ds["PixelData"].is_undefined_length is True

    # Decoded pixels must have identical shape to original
    decoded = jpg_ds.pixel_array
    assert decoded.shape == ds.pixel_array.shape
    assert decoded.dtype == np.uint8


def test_wado_jpeg_rendering_windowing_inversion_and_resize():
    ds_m1 = _make_monochrome_dataset(bits=16, signed=False, photometric="MONOCHROME1", rows=64, cols=64)
    jpg_bytes = transcode_service.render_wado_jpeg_frame(
        ds_m1,
        frame=1,
        quality=85,
        rows=32,
        columns=48,
        window_center=1000.0,
        window_width=1500.0,
        window_shape="LINEAR",
    )
    img = Image.open(io.BytesIO(jpg_bytes))
    assert img.format == "JPEG"
    assert img.size == (48, 32)  # (width=columns, height=rows)

    # Multi-frame US rendering and out-of-range validation
    ds_us = _make_color_us_dataset(num_frames=3, rows=40, cols=60)
    jpg_f2 = transcode_service.render_wado_jpeg_frame(ds_us, frame=2, quality=90)
    img_f2 = Image.open(io.BytesIO(jpg_f2))
    assert img_f2.format == "JPEG"
    assert img_f2.size == (60, 40)

    with pytest.raises(ValueError, match="out of range"):
        transcode_service.render_wado_jpeg_frame(ds_us, frame=4)


def test_transfer_syntax_name_and_transform_keys():
    assert get_transfer_syntax_name(str(JPEG2000Lossless)) == "JPEG 2000 Image Compression (Lossless Only)"
    assert get_transfer_syntax_name(str(JPEGBaseline8Bit)) == "JPEG Baseline (Process 1)"
    assert build_dicom_transform_key(str(JPEG2000Lossless)) == "dicom:ts=1.2.840.10008.1.2.4.90"
    assert (
        build_wado_transform_key(frame=2, quality=85, rows=128, columns=128, window_center=40.0, window_width=400.0)
        == "wado:image/jpeg:f=2:q=85:r=128:c=128:wc=40:ww=400:ws=none"
    )
