"""DICOM pixel classification, transfer syntax transcoding, and WADO-RS JPEG rendering."""

from __future__ import annotations

import copy
import hashlib
import io
from typing import Any, List, Literal, Optional, Sequence

import numpy as np
from PIL import Image
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.encaps import encapsulate
from pydicom.pixels import apply_color_lut, apply_modality_lut, apply_voi_lut, apply_windowing
from pydicom.uid import (
    UID,
    ExplicitVRLittleEndian,
    ImplicitVRLittleEndian,
    JPEG2000Lossless,
    JPEGBaseline8Bit,
)

from gosmart_graphite.core.logging import get_logger

logger = get_logger("gosmart_gs.transcode")

ImageCategory = Literal["MONOCHROME", "COLOR_US", "OTHER"]

# Standard and retired Ultrasound Image Storage SOP Class UIDs
ULTRASOUND_SOP_CLASS_UIDS: frozenset[str] = frozenset(
    {
        "1.2.840.10008.5.1.4.1.1.6.1",  # Ultrasound Image Storage
        "1.2.840.10008.5.1.4.1.1.3.1",  # Ultrasound Multi-frame Image Storage
        "1.2.840.10008.5.1.4.1.1.6.2",  # Enhanced US Volume Storage
        "1.2.840.10008.5.1.4.1.1.6",  # Ultrasound Image Storage (Retired)
        "1.2.840.10008.5.1.4.1.1.3",  # Ultrasound Multi-frame Image Storage (Retired)
    }
)

MONOCHROME_PHOTOMETRIC: frozenset[str] = frozenset({"MONOCHROME1", "MONOCHROME2"})
COLOR_PHOTOMETRIC: frozenset[str] = frozenset(
    {"RGB", "YBR_FULL", "YBR_FULL_422", "YBR_PARTIAL_422", "YBR_PARTIAL_420", "YBR_RCT", "YBR_ICT", "PALETTE COLOR"}
)

CACHEABLE_COMPRESSED_TS_UIDS: frozenset[str] = frozenset(
    {
        str(JPEG2000Lossless),
        str(JPEGBaseline8Bit),
    }
)

_PALETTE_LUT_KEYWORDS: tuple[str, ...] = (
    "RedPaletteColorLookupTableDescriptor",
    "GreenPaletteColorLookupTableDescriptor",
    "BluePaletteColorLookupTableDescriptor",
    "RedPaletteColorLookupTableData",
    "GreenPaletteColorLookupTableData",
    "BluePaletteColorLookupTableData",
    "SegmentedRedPaletteColorLookupTableData",
    "SegmentedGreenPaletteColorLookupTableData",
    "SegmentedBluePaletteColorLookupTableData",
    "PaletteColorLookupTableUID",
)


def get_transfer_syntax_name(ts_uid: Optional[str]) -> Optional[str]:
    """Return the canonical human-readable DICOM Transfer Syntax Name for a UID string."""
    if not ts_uid:
        return None
    cleaned = str(ts_uid).strip()
    if not cleaned:
        return None
    try:
        return str(UID(cleaned).name)
    except Exception:
        return cleaned


def build_dicom_transform_key(ts_uid: str) -> str:
    """Build a canonical deterministic transform_key for a transcoded DICOM Part-10 object."""
    return f"dicom:ts={str(ts_uid).strip()}"


def build_wado_transform_key(
    frame: int = 1,
    quality: int = 90,
    rows: Optional[int] = None,
    columns: Optional[int] = None,
    window_center: Optional[float] = None,
    window_width: Optional[float] = None,
    window_shape: Optional[str] = None,
    media_type: str = "image/jpeg",
) -> str:
    """Build a canonical deterministic transform_key for a rendered WADO-RS/WADO-URI artifact."""
    wc_str = f"{window_center:g}" if window_center is not None else "none"
    ww_str = f"{window_width:g}" if window_width is not None else "none"
    ws_str = str(window_shape).strip().upper() if window_shape else "none"
    return (
        f"wado:{media_type.lower()}:f={int(frame)}:q={int(quality)}"
        f":r={int(rows) if rows else 0}:c={int(columns) if columns else 0}"
        f":wc={wc_str}:ww={ww_str}:ws={ws_str}"
    )


def build_wado_cache_filename(sop_instance_uid: str, transform_key: str, ext: str = "jpg") -> str:
    """Return a deterministic filesystem-safe cache filename for a WADO-rendered object."""
    digest = hashlib.sha256(transform_key.encode("utf-8")).hexdigest()[:16]
    return f"{sop_instance_uid}_{digest}.{ext.lstrip('.')}"


def classify_image_category(
    modality: Optional[str] = None,
    sop_class_uid: Optional[str] = None,
    photometric_interpretation: Optional[str] = None,
    samples_per_pixel: Optional[int] = None,
    bits_allocated: Optional[int] = None,
    has_pixels: bool = True,
) -> ImageCategory:
    """Classify a DICOM instance into MONOCHROME, COLOR_US, or OTHER for syntax preference."""
    if not has_pixels:
        return "OTHER"

    mod = (modality or "").strip().upper()
    sop_cls = (sop_class_uid or "").strip()
    pi = (photometric_interpretation or "").strip().upper()

    is_us = mod == "US" or sop_cls in ULTRASOUND_SOP_CLASS_UIDS
    is_color = (samples_per_pixel == 3) or (pi in COLOR_PHOTOMETRIC)
    is_8bit_compatible = (bits_allocated in (None, 8)) or (pi == "PALETTE COLOR")

    if is_us and is_color and is_8bit_compatible:
        return "COLOR_US"

    if pi in MONOCHROME_PHOTOMETRIC or (samples_per_pixel == 1 and pi != "PALETTE COLOR"):
        return "MONOCHROME"

    return "OTHER"


def classify_dataset(ds: Dataset) -> ImageCategory:
    """Classify a pydicom Dataset into MONOCHROME, COLOR_US, or OTHER."""
    has_pixels = any(tag in ds for tag in ("PixelData", "FloatPixelData", "DoubleFloatPixelData"))
    if not has_pixels:
        return "OTHER"

    modality = str(getattr(ds, "Modality", "") or "")
    sop_class_uid = str(getattr(ds, "SOPClassUID", "") or "")
    pi = str(getattr(ds, "PhotometricInterpretation", "") or "")

    def _to_int(val: Any) -> Optional[int]:
        if val is None or val == "":
            return None
        try:
            return int(val)
        except ValueError, TypeError:
            return None

    return classify_image_category(
        modality=modality,
        sop_class_uid=sop_class_uid,
        photometric_interpretation=pi,
        samples_per_pixel=_to_int(getattr(ds, "SamplesPerPixel", None)),
        bits_allocated=_to_int(getattr(ds, "BitsAllocated", None)),
        has_pixels=True,
    )


def preferred_transfer_syntaxes_for_category(
    category: ImageCategory,
    native_ts_uid: Optional[str] = None,
) -> List[UID]:
    """Return ordered list of preferred Transfer Syntax UIDs for a given image category.

    - MONOCHROME: Strictly JPEG 2000 Lossless Only (.90), then native TS, then uncompressed fallbacks.
      Never proposes JPEG 2000 Lossy (.91).
    - COLOR_US: Strictly JPEG Baseline Process 1 (.50), then native TS, then uncompressed fallbacks.
      Never proposes JPEG 2000.
    - OTHER: Native TS first, then uncompressed fallbacks.
    """
    ordered: List[UID] = []

    def _add(ts: Optional[str | UID]) -> None:
        if not ts:
            return
        uid = UID(str(ts))
        if uid not in ordered:
            ordered.append(uid)

    if category == "MONOCHROME":
        _add(JPEG2000Lossless)
        _add(native_ts_uid)
        _add(ExplicitVRLittleEndian)
        _add(ImplicitVRLittleEndian)
    elif category == "COLOR_US":
        _add(JPEGBaseline8Bit)
        _add(native_ts_uid)
        _add(ExplicitVRLittleEndian)
        _add(ImplicitVRLittleEndian)
    else:
        _add(native_ts_uid)
        _add(ExplicitVRLittleEndian)
        _add(ImplicitVRLittleEndian)

    return ordered


def select_negotiated_transfer_syntax(
    accepted_contexts: Sequence[Any],
    sop_class_uid: str,
    preferred_syntaxes: Sequence[UID | str],
    require_scu_role: bool = False,
) -> Optional[UID]:
    """Select the highest-priority Transfer Syntax accepted by the remote peer for a SOP Class."""
    accepted_ts: set[str] = set()
    target_sop = str(sop_class_uid)
    for cx in accepted_contexts:
        if str(getattr(cx, "abstract_syntax", "")) != target_sop:
            continue
        if require_scu_role and not getattr(cx, "as_scu", True):
            continue
        ts_list = getattr(cx, "transfer_syntax", None) or []
        if isinstance(ts_list, (str, UID)):
            accepted_ts.add(str(ts_list))
        else:
            for ts in ts_list:
                accepted_ts.add(str(ts))

    if not accepted_ts:
        return None

    for pref in preferred_syntaxes:
        if str(pref) in accepted_ts:
            return UID(str(pref))

    # Fallback: return any accepted uncompressed syntax if available, else first accepted
    for fallback in (ExplicitVRLittleEndian, ImplicitVRLittleEndian):
        if str(fallback) in accepted_ts:
            return fallback

    return UID(next(iter(accepted_ts)))


class TranscodeService:
    """Stateless DICOM pixel transcoding and WADO-RS JPEG frame rendering service."""

    @staticmethod
    def _ensure_file_meta(ds: Dataset, ts_uid: UID) -> None:
        if not hasattr(ds, "file_meta") or ds.file_meta is None:
            ds.file_meta = FileMetaDataset()
        if not getattr(ds.file_meta, "MediaStorageSOPClassUID", None) and hasattr(ds, "SOPClassUID"):
            ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID
        if not getattr(ds.file_meta, "MediaStorageSOPInstanceUID", None) and hasattr(ds, "SOPInstanceUID"):
            ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
        ds.file_meta.TransferSyntaxUID = ts_uid

    @staticmethod
    def _encode_jpeg_baseline_process1(ds: Dataset, jpeg_quality: int = 90) -> Dataset:
        """Encode an 8-bit Color or Grayscale dataset into JPEG Baseline (Process 1) (1.2.840.10008.1.2.4.50)."""
        arr = ds.pixel_array
        pi = str(getattr(ds, "PhotometricInterpretation", "") or "").strip().upper()

        if pi == "PALETTE COLOR":
            arr = apply_color_lut(arr, ds)
            if arr.dtype != np.uint8:
                max_val = int(arr.max()) if arr.size else 0
                if max_val > 255:
                    arr = (arr >> 8).astype(np.uint8)
                else:
                    arr = arr.astype(np.uint8)
            for kw in _PALETTE_LUT_KEYWORDS:
                if kw in ds:
                    del ds[kw]
            ds.SamplesPerPixel = 3
            ds.PlanarConfiguration = 0
            ds.BitsAllocated = 8
            ds.BitsStored = 8
            ds.HighBit = 7
            ds.PixelRepresentation = 0
            pi = "RGB"

        if arr.dtype != np.uint8:
            raise ValueError(f"JPEG Baseline (Process 1) requires 8-bit unsigned pixel data; got dtype={arr.dtype}")

        samples = int(getattr(ds, "SamplesPerPixel", 1) or 1)
        num_frames = int(getattr(ds, "NumberOfFrames", 1) or 1)

        if samples == 3:
            if arr.ndim == 3:
                frames = [arr]
            elif arr.ndim == 4:
                frames = [arr[i] for i in range(arr.shape[0])]
            else:
                raise ValueError(f"Unsupported 3-sample pixel array shape for JPEG Baseline: {arr.shape}")
            pil_mode = "RGB"
            target_pi = "YBR_FULL_422"
            save_kwargs: dict[str, Any] = {"format": "JPEG", "quality": int(jpeg_quality), "subsampling": "4:2:2"}
        elif samples == 1:
            if arr.ndim == 2:
                frames = [arr]
            elif arr.ndim == 3:
                frames = [arr[i] for i in range(arr.shape[0])]
            else:
                raise ValueError(f"Unsupported 1-sample pixel array shape for JPEG Baseline: {arr.shape}")
            pil_mode = "L"
            target_pi = pi if pi in MONOCHROME_PHOTOMETRIC else "MONOCHROME2"
            save_kwargs = {"format": "JPEG", "quality": int(jpeg_quality)}
        else:
            raise ValueError(f"Unsupported SamplesPerPixel={samples} for JPEG Baseline (Process 1)")

        encoded_frames: List[bytes] = []
        for frame in frames:
            img = Image.fromarray(frame, mode=pil_mode)
            buf = io.BytesIO()
            img.save(buf, **save_kwargs)
            encoded_frames.append(buf.getvalue())

        ds.PixelData = encapsulate(encoded_frames)
        ds["PixelData"].VR = "OB"
        ds["PixelData"].is_undefined_length = True
        ds.PhotometricInterpretation = target_pi
        if samples == 3:
            ds.PlanarConfiguration = 0
        if len(encoded_frames) > 1 or num_frames > 1:
            ds.NumberOfFrames = len(encoded_frames)
        ds.LossyImageCompression = "01"
        ds.LossyImageCompressionMethod = "ISO_10918_1"
        TranscodeService._ensure_file_meta(ds, JPEGBaseline8Bit)
        return ds

    def transcode_dataset(
        self,
        ds: Dataset,
        target_ts_uid: str | UID,
        jpeg_quality: int = 90,
    ) -> Dataset:
        """Transcode a pydicom Dataset to the requested Transfer Syntax UID.

        Always operates on a deep copy so the caller's original Dataset is never mutated.
        """
        target_uid = UID(str(target_ts_uid))
        working = copy.deepcopy(ds)
        current_ts = getattr(getattr(working, "file_meta", None), "TransferSyntaxUID", None)

        if current_ts is not None and UID(str(current_ts)) == target_uid:
            self._ensure_file_meta(working, target_uid)
            return working

        has_pixels = any(tag in working for tag in ("PixelData", "FloatPixelData", "DoubleFloatPixelData"))
        if not has_pixels:
            self._ensure_file_meta(working, target_uid)
            return working

        # Uncompressed targets: Explicit VR LE / Implicit VR LE
        if not target_uid.is_compressed:
            if current_ts is not None and UID(str(current_ts)).is_compressed:
                working.decompress()
            self._ensure_file_meta(working, target_uid)
            return working

        # JPEG 2000 Lossless Only (1.2.840.10008.1.2.4.90)
        if target_uid == JPEG2000Lossless:
            if current_ts is not None and UID(str(current_ts)).is_compressed:
                working.decompress()
            working.compress(JPEG2000Lossless, encoding_plugin="pylibjpeg")
            self._ensure_file_meta(working, JPEG2000Lossless)
            return working

        # JPEG Baseline (Process 1) (1.2.840.10008.1.2.4.50)
        if target_uid == JPEGBaseline8Bit:
            return self._encode_jpeg_baseline_process1(working, jpeg_quality=jpeg_quality)

        raise NotImplementedError(
            f"Unsupported target transfer syntax for transcoding: {target_uid} ({target_uid.name})"
        )

    @staticmethod
    def _normalize_to_uint8(arr: np.ndarray) -> np.ndarray:
        """Linearly normalize a numeric 2D array to uint8 [0, 255]."""
        arr_f = arr.astype(np.float64, copy=False)
        min_v = float(np.nanmin(arr_f)) if arr_f.size else 0.0
        max_v = float(np.nanmax(arr_f)) if arr_f.size else 0.0
        if max_v <= min_v:
            return np.zeros(arr_f.shape, dtype=np.uint8)
        scaled = (arr_f - min_v) / (max_v - min_v) * 255.0
        return np.clip(np.rint(scaled), 0, 255).astype(np.uint8)

    @staticmethod
    def _apply_explicit_window(
        arr: np.ndarray,
        center: float,
        width: float,
        shape: Optional[str] = None,
    ) -> np.ndarray:
        """Apply explicit VOI window center/width/shape and scale to uint8 [0, 255]."""
        arr_f = arr.astype(np.float64, copy=False)
        w = max(float(width), 1e-6)
        c = float(center)
        fn = (shape or "LINEAR").strip().upper()

        if fn == "SIGMOID":
            out = 255.0 / (1.0 + np.exp(-4.0 * (arr_f - c) / w))
        elif fn == "LINEAR_EXACT":
            lower = c - w / 2.0
            upper = c + w / 2.0
            out = np.where(
                arr_f <= lower,
                0.0,
                np.where(arr_f > upper, 255.0, ((arr_f - c) / w + 0.5) * 255.0),
            )
        else:
            # Standard DICOM PS3.3 C.11.2.1.2 LINEAR
            eff_w = max(w - 1.0, 1.0)
            lower = c - 0.5 - eff_w / 2.0
            upper = c - 0.5 + eff_w / 2.0
            out = np.where(
                arr_f <= lower,
                0.0,
                np.where(arr_f > upper, 255.0, ((arr_f - (c - 0.5)) / eff_w + 0.5) * 255.0),
            )
        return np.clip(np.rint(out), 0, 255).astype(np.uint8)

    def render_wado_jpeg_frame(
        self,
        ds: Dataset,
        frame: int = 1,
        quality: int = 90,
        rows: Optional[int] = None,
        columns: Optional[int] = None,
        window_center: Optional[float] = None,
        window_width: Optional[float] = None,
        window_shape: Optional[str] = None,
    ) -> bytes:
        """Render a 1-based DICOM frame to standard baseline JPEG bytes for WADO-RS / WADO-URI."""
        if not any(tag in ds for tag in ("PixelData", "FloatPixelData", "DoubleFloatPixelData")):
            raise ValueError("DICOM dataset contains no PixelData to render")

        num_frames = int(getattr(ds, "NumberOfFrames", 1) or 1)
        if frame < 1 or frame > num_frames:
            raise ValueError(f"Requested frame {frame} out of range (1..{num_frames})")

        arr = ds.pixel_array
        samples = int(getattr(ds, "SamplesPerPixel", 1) or 1)
        pi = str(getattr(ds, "PhotometricInterpretation", "MONOCHROME2") or "MONOCHROME2").strip().upper()

        # Slice the requested 1-based frame
        if num_frames > 1:
            frame_arr = arr[frame - 1]
        elif samples == 3 and arr.ndim == 4:
            frame_arr = arr[frame - 1]
        elif samples == 1 and arr.ndim == 3:
            frame_arr = arr[frame - 1]
        else:
            frame_arr = arr

        if pi == "PALETTE COLOR":
            rgb = apply_color_lut(frame_arr, ds)
            if rgb.dtype != np.uint8:
                rgb = (rgb >> 8).astype(np.uint8) if int(rgb.max()) > 255 else rgb.astype(np.uint8)
            img = Image.fromarray(rgb, mode="RGB")
        elif samples == 3:
            rgb = frame_arr if frame_arr.dtype == np.uint8 else self._normalize_to_uint8(frame_arr)
            img = Image.fromarray(rgb, mode="RGB")
        else:
            # Monochrome: apply Modality LUT then VOI windowing
            mod_arr = apply_modality_lut(frame_arr, ds)
            if window_center is not None and window_width is not None:
                gray = self._apply_explicit_window(mod_arr, window_center, window_width, window_shape)
            elif "VOILUTSequence" in ds:
                voi = apply_voi_lut(mod_arr, ds)
                gray = self._normalize_to_uint8(voi)
            elif "WindowCenter" in ds and "WindowWidth" in ds:
                voi = apply_windowing(mod_arr, ds)
                gray = self._normalize_to_uint8(voi)
            else:
                gray = self._normalize_to_uint8(mod_arr)

            if pi == "MONOCHROME1":
                gray = (255 - gray).astype(np.uint8)
            img = Image.fromarray(gray, mode="L")

        # Optional viewport resizing
        if rows or columns:
            orig_w, orig_h = img.size
            if rows and columns:
                target_w, target_h = int(columns), int(rows)
            elif rows:
                target_h = int(rows)
                target_w = max(1, int(round(orig_w * (target_h / max(orig_h, 1)))))
            else:
                target_w = int(columns or orig_w)
                target_h = max(1, int(round(orig_h * (target_w / max(orig_w, 1)))))
            if (target_w, target_h) != (orig_w, orig_h):
                img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=max(1, min(100, int(quality))))
        return buf.getvalue()


transcode_service = TranscodeService()
