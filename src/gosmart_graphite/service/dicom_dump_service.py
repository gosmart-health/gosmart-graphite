"""DICOM Dump formatter returning Markdown tables for single SOP Instances."""

import asyncio
import io
import struct
from typing import Any, Dict, List, Optional, Tuple

import pydicom
from pydicom.charset import convert_encodings
from pydicom.datadict import dictionary_description, dictionary_VR
from pydicom.dataelem import RawDataElement, convert_raw_data_element
from pydicom.dataset import Dataset
from pydicom.filereader import _read_file_meta_info, read_preamble
from pydicom.multival import MultiValue
from pydicom.tag import BaseTag, Tag
from pydicom.uid import UID

from gosmart_graphite.actor.audit_actor import record_audit
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.service.dicomweb_service import dicomweb_service
from gosmart_graphite.service.media_service import media_service

logger = get_logger("gosmart_gs.dicom_dump")

BINARY_VRS = frozenset({"OB", "OD", "OF", "OL", "OV", "OW", "UN"})
EXPLICIT_LONG_VRS = frozenset(
    {b"OB", b"OD", b"OF", b"OL", b"OV", b"OW", b"SQ", b"SV", b"UC", b"UN", b"UR", b"UT", b"UV"}
)
UNDEFINED_LENGTH = 0xFFFFFFFF

ITEM_TAG = Tag(0xFFFE, 0xE000)
ITEM_DELIM_TAG = Tag(0xFFFE, 0xE00D)
SEQ_DELIM_TAG = Tag(0xFFFE, 0xE0DD)
SPECIFIC_CHARSET_TAG = Tag(0x0008, 0x0005)
PIXEL_DATA_TAG = Tag(0x7FE0, 0x0010)

DEFAULT_MAX_VALUE_LENGTH = 128
DEFAULT_MAX_DEPTH = 16


def _escape_md_cell(text: str) -> str:
    """Escape characters that would break a GitHub-Flavored Markdown table cell."""
    return text.replace("\r\n", "<br>").replace("\r", "<br>").replace("\n", "<br>").replace("|", r"\|")


def _format_tag(tag: BaseTag, depth: int = 0) -> str:
    """Format a DICOM tag with '>' nesting prefixes wrapped in backticks."""
    prefix = ">" * depth
    return f"`{prefix}({tag.group:04X},{tag.element:04X})`"


def _format_length(length: Optional[int]) -> str:
    """Format a DICOM element byte length for display."""
    if length is None:
        return ""
    if length == UNDEFINED_LENGTH:
        return "Undefined"
    return str(length)


def _format_binary_placeholder(length: Optional[int]) -> str:
    """Return a concise placeholder for binary VR values without dumping raw bytes."""
    if length is None:
        return "`<binary>`"
    if length == UNDEFINED_LENGTH:
        return "`<binary, undefined length>`"
    return f"`<binary, {length} bytes>`"


def _format_at_value(val: Any) -> str:
    """Format Attribute Tag (AT) values as (GGGG,EEEE)."""
    if isinstance(val, (MultiValue, list, tuple)):
        return "\\".join(f"({Tag(v).group:04X},{Tag(v).element:04X})" for v in val)
    t = Tag(val)
    return f"({t.group:04X},{t.element:04X})"


def _truncate_value(text: str, max_value_length: int) -> str:
    """Truncate a formatted value string to at most max_value_length characters."""
    if max_value_length <= 0 or len(text) <= max_value_length:
        return text
    if max_value_length <= 3:
        return text[:max_value_length]
    return f"{text[: max_value_length - 3]}..."


def _format_scalar_or_multivalue(val: Any, vr: str) -> str:
    """Convert a decoded non-binary, non-sequence DICOM value to a readable string."""
    if val is None or val == "":
        return ""
    if vr == "AT":
        return _format_at_value(val)
    if isinstance(val, (MultiValue, list, tuple)):
        return "\\".join(str(item).strip("\x00") for item in val)
    if isinstance(val, bytes):
        return val.decode("ascii", errors="replace").strip("\x00").strip()
    return str(val).strip("\x00").strip()


def _format_data_cell(val: Any, vr: str, length: Optional[int], max_value_length: int) -> str:
    """Format the Data column value for a non-sequence element."""
    if vr in BINARY_VRS:
        return _format_binary_placeholder(length)
    raw_text = _format_scalar_or_multivalue(val, vr)
    if not raw_text:
        return ""
    truncated = _truncate_value(raw_text, max_value_length)
    return _escape_md_cell(truncated)


def _lookup_description(tag: BaseTag, private_creators: Dict[Tuple[int, int], str]) -> str:
    """Resolve DICOM dictionary description, handling private creators and unknown tags."""
    if tag.is_private:
        if 0x0010 <= tag.element <= 0x00FF:
            return "Private Creator"
        block = (tag.element >> 8) & 0xFF
        creator = private_creators.get((tag.group, block))
        if creator:
            return _escape_md_cell(f"[{creator}] Private tag data")
        return "Private tag data"
    try:
        desc = dictionary_description(tag)
        if desc:
            return _escape_md_cell(desc)
    except KeyError:
        pass
    return "Unknown Tag"


def _resolve_implicit_vr(tag: BaseTag) -> str:
    """Look up the VR for an implicit-VR element, defaulting safely."""
    if tag == PIXEL_DATA_TAG:
        return "OB"
    if tag.is_private:
        if 0x0010 <= tag.element <= 0x00FF:
            return "LO"
        return "UN"
    try:
        vr = dictionary_VR(tag)
        # Multi-VR dictionary entries like "US or SS" cannot be used directly in decoders.
        if " or " in vr:
            return vr.split(" or ", 1)[0].strip()
        return vr
    except KeyError:
        return "UN"


def _make_row(tag_str: str, vr: str, length_str: str, data_str: str, desc_str: str) -> str:
    return f"| {tag_str} | {vr} | {length_str} | {data_str} | {desc_str} |"


def _decode_raw_value(
    tag: BaseTag,
    vr: str,
    raw_bytes: bytes,
    value_tell: int,
    length: int,
    is_implicit_vr: bool,
    is_little_endian: bool,
    encoding: List[str],
) -> Any:
    """Decode raw element bytes using pydicom's own converter, falling back safely on errors."""
    raw_elem = RawDataElement(
        tag=tag,
        VR=vr,
        length=length,
        value=raw_bytes,
        value_tell=value_tell,
        is_implicit_VR=is_implicit_vr,
        is_little_endian=is_little_endian,
    )
    try:
        converted = convert_raw_data_element(raw_elem, encoding=encoding)
        return converted.value
    except Exception:
        try:
            return raw_bytes.decode(encoding[0] if encoding else "latin-1", errors="replace").strip("\x00").strip()
        except Exception:
            return ""


def _read_element_header(
    fp: io.BytesIO,
    is_implicit_vr: bool,
    is_little_endian: bool,
    end_pos: Optional[int],
) -> Optional[Tuple[BaseTag, Optional[str], int, int]]:
    """Read a single DICOM element header from fp.

    Returns (tag, vr_or_none, length, value_tell) or None on EOF/boundary.
    """
    pos = fp.tell()
    if end_pos is not None and pos >= end_pos:
        return None
    header = fp.read(4)
    if len(header) < 4:
        return None

    endian = "<" if is_little_endian else ">"
    group, element = struct.unpack(f"{endian}HH", header)
    tag = Tag(group, element)

    # Item and delimitation tags are always encoded without VR and with a 4-byte length.
    if tag in (ITEM_TAG, ITEM_DELIM_TAG, SEQ_DELIM_TAG):
        len_bytes = fp.read(4)
        if len(len_bytes) < 4:
            return None
        (length,) = struct.unpack(f"{endian}I", len_bytes)
        return tag, None, length, fp.tell()

    if is_implicit_vr:
        len_bytes = fp.read(4)
        if len(len_bytes) < 4:
            return None
        (length,) = struct.unpack(f"{endian}I", len_bytes)
        return tag, None, length, fp.tell()

    vr_bytes = fp.read(2)
    if len(vr_bytes) < 2:
        return None
    if vr_bytes in EXPLICIT_LONG_VRS:
        rest = fp.read(6)
        if len(rest) < 6:
            return None
        (length,) = struct.unpack(f"{endian}I", rest[2:6])
    else:
        len_bytes = fp.read(2)
        if len(len_bytes) < 2:
            return None
        (length,) = struct.unpack(f"{endian}H", len_bytes)

    vr = vr_bytes.decode("ascii", errors="replace")
    return tag, vr, length, fp.tell()


def _skip_undefined_item_body(
    fp: io.BytesIO,
    is_implicit_vr: bool,
    is_little_endian: bool,
    end_pos: Optional[int],
) -> None:
    while True:
        pos = fp.tell()
        hdr = _read_element_header(fp, is_implicit_vr, is_little_endian, end_pos)
        if hdr is None:
            return
        t, raw_vr, length, _ = hdr
        if t == ITEM_DELIM_TAG:
            return
        if t == SEQ_DELIM_TAG:
            fp.seek(pos)
            return
        if length == UNDEFINED_LENGTH:
            vr = raw_vr if raw_vr is not None else _resolve_implicit_vr(t)
            is_seq = vr == "SQ" or (raw_vr is None and t != PIXEL_DATA_TAG and t != ITEM_TAG)
            _skip_undefined_value(fp, is_implicit_vr, is_little_endian, end_pos, is_sequence=is_seq)
        else:
            fp.seek(length, io.SEEK_CUR)


def _skip_undefined_value(
    fp: io.BytesIO,
    is_implicit_vr: bool,
    is_little_endian: bool,
    end_pos: Optional[int],
    is_sequence: bool,
) -> None:
    """Advance fp past an undefined-length binary/encapsulated value or sequence."""
    endian = "<" if is_little_endian else ">"
    if not is_sequence:
        # Encapsulated pixel data / undefined-length OB/OW consists of Item (FFFE,E000) fragments
        # terminated by Sequence Delimitation Item (FFFE,E0DD).
        while True:
            if end_pos is not None and fp.tell() >= end_pos:
                return
            hdr = fp.read(8)
            if len(hdr) < 8:
                return
            group, element, frag_len = struct.unpack(f"{endian}HHI", hdr)
            if Tag(group, element) == SEQ_DELIM_TAG:
                return
            if frag_len != UNDEFINED_LENGTH:
                fp.seek(frag_len, io.SEEK_CUR)
    else:
        while True:
            hdr = _read_element_header(fp, is_implicit_vr, is_little_endian, end_pos)
            if hdr is None:
                return
            t, raw_vr, length, _ = hdr
            if t == SEQ_DELIM_TAG:
                return
            if t == ITEM_TAG:
                if length != UNDEFINED_LENGTH:
                    fp.seek(length, io.SEEK_CUR)
                else:
                    _skip_undefined_item_body(fp, is_implicit_vr, is_little_endian, end_pos)
            elif length == UNDEFINED_LENGTH:
                vr = raw_vr if raw_vr is not None else _resolve_implicit_vr(t)
                is_seq = vr == "SQ" or (raw_vr is None and t != PIXEL_DATA_TAG and t != ITEM_TAG)
                _skip_undefined_value(fp, is_implicit_vr, is_little_endian, end_pos, is_sequence=is_seq)
            else:
                fp.seek(length, io.SEEK_CUR)


def _count_sequence_items_and_emit(
    fp: io.BytesIO,
    seq_length: int,
    is_implicit_vr: bool,
    is_little_endian: bool,
    encoding: List[str],
    depth: int,
    include_private: bool,
    max_value_length: int,
    max_depth: Optional[int],
    end_pos: Optional[int],
) -> Tuple[int, List[str]]:
    """Parse sequence items from fp and return (item_count, child_markdown_rows)."""
    seq_end = (
        end_pos if seq_length == UNDEFINED_LENGTH else min(fp.tell() + seq_length, end_pos or (fp.tell() + seq_length))
    )
    if max_depth is not None and depth > max_depth:
        item_count = 0
        while True:
            if seq_end is not None and fp.tell() >= seq_end:
                break
            hdr = _read_element_header(fp, is_implicit_vr, is_little_endian, seq_end)
            if hdr is None:
                break
            tag, _, length, _ = hdr
            if tag == SEQ_DELIM_TAG:
                break
            if tag == ITEM_TAG:
                item_count += 1
                if length != UNDEFINED_LENGTH:
                    fp.seek(length, io.SEEK_CUR)
                else:
                    _skip_undefined_item_body(fp, is_implicit_vr, is_little_endian, seq_end)
            elif length != UNDEFINED_LENGTH:
                fp.seek(length, io.SEEK_CUR)
        notice_row = _make_row(
            _format_tag(ITEM_TAG, depth),
            "",
            "",
            f"*(max nesting depth {max_depth} reached)*",
            "",
        )
        return item_count, [notice_row]

    rows: List[str] = []
    item_count = 0
    while True:
        if seq_end is not None and fp.tell() >= seq_end:
            break
        hdr = _read_element_header(fp, is_implicit_vr, is_little_endian, seq_end)
        if hdr is None:
            break
        tag, _, item_length, _ = hdr
        if tag == SEQ_DELIM_TAG:
            break
        if tag != ITEM_TAG:
            if item_length != UNDEFINED_LENGTH:
                fp.seek(item_length, io.SEEK_CUR)
            continue

        item_count += 1
        rows.append(
            _make_row(
                _format_tag(ITEM_TAG, depth),
                "",
                _format_length(item_length),
                "",
                f"Item #{item_count}",
            )
        )
        item_end = (
            seq_end
            if item_length == UNDEFINED_LENGTH
            else min(fp.tell() + item_length, seq_end if seq_end is not None else fp.tell() + item_length)
        )
        _walk_stream(
            fp=fp,
            rows=rows,
            is_implicit_vr=is_implicit_vr,
            is_little_endian=is_little_endian,
            encoding=list(encoding),
            depth=depth,
            include_private=include_private,
            max_value_length=max_value_length,
            max_depth=max_depth,
            end_pos=item_end,
            stop_on_item_delim=(item_length == UNDEFINED_LENGTH),
            meta_out=None,
        )
    return item_count, rows


def _walk_stream(
    fp: io.BytesIO,
    rows: List[str],
    is_implicit_vr: bool,
    is_little_endian: bool,
    encoding: List[str],
    depth: int,
    include_private: bool,
    max_value_length: int,
    max_depth: Optional[int],
    end_pos: Optional[int],
    stop_on_item_delim: bool = False,
    meta_out: Optional[Dict[str, str]] = None,
) -> None:
    """Walk a DICOM binary stream emitting Markdown table rows with exact wire lengths."""
    private_creators: Dict[Tuple[int, int], str] = {}

    while True:
        hdr = _read_element_header(fp, is_implicit_vr, is_little_endian, end_pos)
        if hdr is None:
            break
        tag, raw_vr, length, value_tell = hdr

        if stop_on_item_delim and tag == ITEM_DELIM_TAG:
            break
        if tag == SEQ_DELIM_TAG:
            break

        vr = raw_vr if raw_vr is not None else _resolve_implicit_vr(tag)

        # Heuristic for implicit-VR undefined-length sequences (non-PixelData).
        is_sequence = vr == "SQ" or (
            raw_vr is None and length == UNDEFINED_LENGTH and tag != PIXEL_DATA_TAG and tag != ITEM_TAG
        )
        if is_sequence:
            vr = "SQ"
            seq_row_idx = len(rows)
            rows.append("")  # Placeholder replaced once item_count is known
            item_count, child_rows = _count_sequence_items_and_emit(
                fp=fp,
                seq_length=length,
                is_implicit_vr=is_implicit_vr,
                is_little_endian=is_little_endian,
                encoding=encoding,
                depth=depth + 1,
                include_private=include_private,
                max_value_length=max_value_length,
                max_depth=max_depth,
                end_pos=end_pos,
            )
            if not include_private and tag.is_private:
                rows.pop(seq_row_idx)
                continue
            item_label = (
                "*(0 items)*" if item_count == 0 else ("*(1 item)*" if item_count == 1 else f"*({item_count} items)*")
            )
            desc = _lookup_description(tag, private_creators)
            rows[seq_row_idx] = _make_row(
                _format_tag(tag, depth),
                f"`{vr}`",
                _format_length(length),
                item_label,
                desc,
            )
            rows.extend(child_rows)
            continue

        # Handle binary VRs and undefined-length non-sequence values without reading raw bytes.
        if vr in BINARY_VRS or length == UNDEFINED_LENGTH:
            if length == UNDEFINED_LENGTH:
                _skip_undefined_value(fp, is_implicit_vr, is_little_endian, end_pos, is_sequence=False)
            else:
                fp.seek(length, io.SEEK_CUR)
            if include_private or not tag.is_private:
                desc = _lookup_description(tag, private_creators)
                rows.append(
                    _make_row(
                        _format_tag(tag, depth),
                        f"`{vr}`",
                        _format_length(length),
                        _format_binary_placeholder(length),
                        desc,
                    )
                )
            continue

        raw_bytes = fp.read(length)
        decoded_val = _decode_raw_value(
            tag=tag,
            vr=vr,
            raw_bytes=raw_bytes,
            value_tell=value_tell,
            length=length,
            is_implicit_vr=is_implicit_vr,
            is_little_endian=is_little_endian,
            encoding=encoding,
        )

        # Track SpecificCharacterSet for subsequent text decoding in this scope.
        if tag == SPECIFIC_CHARSET_TAG and decoded_val:
            try:
                encoding[:] = list(convert_encodings(decoded_val))
            except Exception:
                pass

        # Track Private Creator names so private tags in the same group display their creator.
        if tag.is_private and 0x0010 <= tag.element <= 0x00FF and decoded_val:
            private_creators[(tag.group, tag.element)] = str(decoded_val).strip()

        if meta_out is not None and tag == Tag(0x0008, 0x0018) and decoded_val:
            meta_out["sop_instance_uid"] = str(decoded_val).strip()

        if not include_private and tag.is_private:
            continue

        desc = _lookup_description(tag, private_creators)
        data_cell = _format_data_cell(decoded_val, vr, length, max_value_length)
        rows.append(
            _make_row(
                _format_tag(tag, depth),
                f"`{vr}`",
                _format_length(length),
                data_cell,
                desc,
            )
        )


def _build_markdown_document(sop_instance_uid: Optional[str], rows: List[str]) -> str:
    """Assemble the final Markdown dump stream with heading and GFM table."""
    title = f"### DICOM Dump: `{sop_instance_uid}`" if sop_instance_uid else "### DICOM Dump"
    header = [
        title,
        "",
        "| Tag | VR | Length | Data | Description |",
        "| :--- | :--- | ---: | :--- | :--- |",
    ]
    return "\n".join(header + rows)


def _read_part10_meta(fp: io.BytesIO) -> Tuple[Optional[int], Optional[str], List[Tuple[BaseTag, str, int, Any]]]:
    """Detect Part-10 DICOM file meta info, returning (dataset_offset, transfer_syntax_uid, meta_elements)."""
    start_pos = fp.tell()
    fp.seek(0)
    has_dicm = False
    file_size = fp.seek(0, io.SEEK_END)
    if file_size >= 132:
        fp.seek(128)
        has_dicm = fp.read(4) == b"DICM"

    if not has_dicm:
        fp.seek(start_pos)
        return None, None, []

    # Parse group 0002 explicitly as Explicit VR Little Endian to preserve wire lengths.
    fp.seek(132)
    meta_elements: List[Tuple[BaseTag, str, int, Any]] = []
    ts_uid: Optional[str] = None
    while True:
        elem_start = fp.tell()
        hdr = _read_element_header(fp, is_implicit_vr=False, is_little_endian=True, end_pos=file_size)
        if hdr is None:
            break
        tag, raw_vr, length, value_tell = hdr
        if tag.group != 0x0002:
            fp.seek(elem_start)
            break
        vr = raw_vr if raw_vr is not None else _resolve_implicit_vr(tag)
        if vr in BINARY_VRS or length == UNDEFINED_LENGTH:
            if length != UNDEFINED_LENGTH:
                fp.seek(length, io.SEEK_CUR)
            meta_elements.append((tag, vr, length, None))
            continue
        raw_bytes = fp.read(length)
        val = _decode_raw_value(
            tag=tag,
            vr=vr,
            raw_bytes=raw_bytes,
            value_tell=value_tell,
            length=length,
            is_implicit_vr=False,
            is_little_endian=True,
            encoding=["iso8859"],
        )
        if tag == Tag(0x0002, 0x0010) and val:
            ts_uid = str(val).strip()
        meta_elements.append((tag, vr, length, val))

    return fp.tell(), ts_uid, meta_elements


def _infer_transfer_syntax(raw_bytes: bytes, ts_uid_str: Optional[str]) -> Tuple[bool, bool]:
    """Determine (is_implicit_vr, is_little_endian) from Transfer Syntax UID or pydicom fallback."""
    if ts_uid_str:
        try:
            uid = UID(ts_uid_str)
            return bool(uid.is_implicit_VR), bool(uid.is_little_endian)
        except Exception:
            pass

    # Raw/meta-less DICOM fallback: let pydicom sniff VR/endianness.
    try:
        fp = io.BytesIO(raw_bytes)
        read_preamble(fp, force=True)
        meta = _read_file_meta_info(fp)
        if meta and hasattr(meta, "TransferSyntaxUID"):
            uid = UID(str(meta.TransferSyntaxUID))
            return bool(uid.is_implicit_VR), bool(uid.is_little_endian)
    except Exception:
        pass

    try:
        ds = pydicom.dcmread(io.BytesIO(raw_bytes), force=True, stop_before_pixels=True)
        return bool(ds.is_implicit_VR), bool(ds.is_little_endian)
    except Exception:
        return True, True


def dump_dicom_bytes_to_markdown(
    raw_bytes: bytes,
    *,
    sop_instance_uid: Optional[str] = None,
    include_file_meta: bool = True,
    include_private: bool = True,
    max_value_length: int = DEFAULT_MAX_VALUE_LENGTH,
    max_depth: Optional[int] = DEFAULT_MAX_DEPTH,
) -> str:
    """Parse raw DICOM Part-10 (or raw dataset) bytes and return a Markdown table dump."""
    fp = io.BytesIO(raw_bytes)
    dataset_offset, ts_uid_str, meta_elements = _read_part10_meta(fp)
    is_implicit_vr, is_little_endian = _infer_transfer_syntax(raw_bytes, ts_uid_str)

    rows: List[str] = []
    if include_file_meta and meta_elements:
        for tag, vr, length, val in meta_elements:
            desc = _lookup_description(tag, {})
            data_cell = _format_data_cell(val, vr, length, max_value_length)
            rows.append(
                _make_row(
                    _format_tag(tag, 0),
                    f"`{vr}`",
                    _format_length(length),
                    data_cell,
                    desc,
                )
            )

    fp.seek(dataset_offset if dataset_offset is not None else 0)
    discovered_meta: Dict[str, str] = {}
    _walk_stream(
        fp=fp,
        rows=rows,
        is_implicit_vr=is_implicit_vr,
        is_little_endian=is_little_endian,
        encoding=["iso8859"],
        depth=0,
        include_private=include_private,
        max_value_length=max_value_length,
        max_depth=max_depth,
        end_pos=len(raw_bytes),
        meta_out=discovered_meta,
    )

    effective_uid = sop_instance_uid or discovered_meta.get("sop_instance_uid")
    return _build_markdown_document(effective_uid, rows)


def dump_dataset_to_markdown(
    ds: Dataset,
    *,
    sop_instance_uid: Optional[str] = None,
    include_file_meta: bool = True,
    include_private: bool = True,
    max_value_length: int = DEFAULT_MAX_VALUE_LENGTH,
    max_depth: Optional[int] = DEFAULT_MAX_DEPTH,
) -> str:
    """Serialize an in-memory pydicom Dataset and return its Markdown table dump with exact wire lengths."""
    buf = io.BytesIO()
    if hasattr(ds, "file_meta") and ds.file_meta and getattr(ds.file_meta, "TransferSyntaxUID", None):
        ds.save_as(buf, enforce_file_format=True)
    else:
        ds.save_as(buf, enforce_file_format=False)
    uid = sop_instance_uid or (str(getattr(ds, "SOPInstanceUID", "")) or None)
    return dump_dicom_bytes_to_markdown(
        buf.getvalue(),
        sop_instance_uid=uid,
        include_file_meta=include_file_meta and bool(getattr(ds, "file_meta", None)),
        include_private=include_private,
        max_value_length=max_value_length,
        max_depth=max_depth,
    )


async def get_instance_dicom_dump_markdown(
    sop_instance_uid: str,
    *,
    accessible_group_ids: Optional[List[str]] = None,
    include_file_meta: bool = True,
    include_private: bool = True,
    max_value_length: int = DEFAULT_MAX_VALUE_LENGTH,
    max_depth: Optional[int] = DEFAULT_MAX_DEPTH,
    actor_id: str = "service:dicom",
    actor: str = "api",
    test_id: Optional[str] = None,
) -> Optional[str]:
    """Locate a SOP Instance (with ReBAC scoping), read bytes via MediaService, and return a Markdown dump."""
    inst_info = await asyncio.to_thread(
        dicomweb_service.find_instance_storage_info,
        sop_instance_uid,
        None,
        None,
        accessible_group_ids,
    )
    if not inst_info or not inst_info.get("storage_uri"):
        record_audit(
            action=AuditAction.DICOM_INSTANCE_DUMPED.value,
            status_code=404,
            status_message="Not Found",
            severity="WARNING",
            actor_id=actor_id,
            actor=actor,
            target_id=f"sop_instance:{sop_instance_uid}",
            target=sop_instance_uid,
            result="Instance not found or not accessible for DICOM dump",
            details={"sop_instance_uid": sop_instance_uid},
            test_id=test_id,
        )
        return None

    storage_uri = inst_info["storage_uri"]
    raw_bytes = await media_service.read(storage_uri)
    markdown = await asyncio.to_thread(
        dump_dicom_bytes_to_markdown,
        raw_bytes,
        sop_instance_uid=sop_instance_uid,
        include_file_meta=include_file_meta,
        include_private=include_private,
        max_value_length=max_value_length,
        max_depth=max_depth,
    )

    record_audit(
        action=AuditAction.DICOM_INSTANCE_DUMPED.value,
        status_code=200,
        status_message="OK",
        severity="INFO",
        actor_id=actor_id,
        actor=actor,
        target_id=f"sop_instance:{sop_instance_uid}",
        target=sop_instance_uid,
        result=f"DICOM dump generated from {storage_uri}",
        details={
            "sop_instance_uid": sop_instance_uid,
            "storage_uri": storage_uri,
            "max_value_length": max_value_length,
            "include_private": include_private,
            "include_file_meta": include_file_meta,
            "max_depth": max_depth,
            "size_bytes": len(raw_bytes),
        },
        test_id=test_id,
    )
    return markdown
