"""Zero-dependency parser and ACK generator for HL7 v2 messages (with ORU^R01 trigger support)."""

from __future__ import annotations

from datetime import datetime
from typing import Any


class Hl7Message:
    """Represents a parsed HL7 v2 message."""

    def __init__(
        self,
        raw_text: str,
        field_sep: str = "|",
        comp_sep: str = "^",
        rep_sep: str = "~",
        subcomp_sep: str = "&",
    ) -> None:
        self.raw_text = raw_text
        self.field_sep = field_sep
        self.comp_sep = comp_sep
        self.rep_sep = rep_sep
        self.subcomp_sep = subcomp_sep
        self.segments: list[tuple[str, list[str]]] = []
        self._segment_map: dict[str, list[list[str]]] = {}

    def get_segment(self, name: str) -> list[str] | None:
        """Get the first segment with the given name."""
        segs = self._segment_map.get(name.upper())
        return segs[0] if segs else None

    def get_segments(self, name: str) -> list[list[str]]:
        """Get all segments with the given name."""
        return self._segment_map.get(name.upper(), [])

    def get_field(self, segment_name: str, field_index: int, default: str = "") -> str:
        """Get raw field string from the first matching segment by 1-based index."""
        seg = self.get_segment(segment_name)
        if not seg:
            return default
        if field_index < len(seg):
            return seg[field_index]
        return default

    def get_component(self, segment_name: str, field_index: int, comp_index: int, default: str = "") -> str:
        """Get component from a field by 1-based component index."""
        field_val = self.get_field(segment_name, field_index)
        if not field_val:
            return default
        comps = field_val.split(self.comp_sep)
        if 1 <= comp_index <= len(comps):
            return comps[comp_index - 1]
        return default


def parse_hl7_message(raw_msg: str | bytes) -> Hl7Message:
    """Parse an HL7 v2 message into a structured Hl7Message object."""
    if isinstance(raw_msg, bytes):
        raw_text = raw_msg.decode("utf-8", errors="replace")
    else:
        raw_text = str(raw_msg)

    # Normalize line breaks: handle \r\n, \n, \r
    normalized = raw_text.replace("\r\n", "\r").replace("\n", "\r")
    lines = [line.strip() for line in normalized.split("\r") if line.strip()]

    if not lines:
        raise ValueError("Empty HL7 message")

    msh_line = lines[0]
    if not msh_line.startswith("MSH"):
        raise ValueError(f"HL7 message must begin with MSH segment, got: {msh_line[:10]}")
    if len(msh_line) < 4:
        raise ValueError("Malformed MSH segment: missing field separator")

    field_sep = msh_line[3]
    encoding_chars = msh_line[4:8]
    comp_sep = encoding_chars[0] if len(encoding_chars) > 0 else "^"
    rep_sep = encoding_chars[1] if len(encoding_chars) > 1 else "~"
    subcomp_sep = encoding_chars[3] if len(encoding_chars) > 3 else "&"

    msg = Hl7Message(
        raw_text=raw_text,
        field_sep=field_sep,
        comp_sep=comp_sep,
        rep_sep=rep_sep,
        subcomp_sep=subcomp_sep,
    )

    for line in lines:
        if line.startswith("MSH"):
            # MSH-1 is the separator itself, so MSH-2 is encoding characters
            parts = line.split(field_sep)
            msh_fields = ["MSH", field_sep] + parts[1:]
            msg.segments.append(("MSH", msh_fields))
            msg._segment_map.setdefault("MSH", []).append(msh_fields)
        else:
            parts = line.split(field_sep)
            seg_name = parts[0].upper()
            msg.segments.append((seg_name, parts))
            msg._segment_map.setdefault(seg_name, []).append(parts)

    return msg


def extract_hl7_header(msg: Hl7Message) -> dict[str, str]:
    """Extract standard MSH header routing and correlation fields."""
    raw_msg_type = msg.get_field("MSH", 9).strip()
    comps = raw_msg_type.split(msg.comp_sep) if raw_msg_type else []
    msg_code = comps[0].strip().upper() if len(comps) >= 1 and comps[0].strip() else ""
    trigger_event = comps[1].strip().upper() if len(comps) >= 2 and comps[1].strip() else ""
    normalized_type = f"{msg_code}^{trigger_event}" if (msg_code and trigger_event) else msg_code

    return {
        "sending_application": msg.get_field("MSH", 3).strip(),
        "sending_facility": msg.get_field("MSH", 4).strip(),
        "receiving_application": msg.get_field("MSH", 5).strip(),
        "receiving_facility": msg.get_field("MSH", 6).strip(),
        "message_type_raw": raw_msg_type,
        "message_type": normalized_type,
        "message_code": msg_code,
        "trigger_event": trigger_event,
        "message_control_id": msg.get_field("MSH", 10).strip() or "UNKNOWN_MSG_ID",
        "version_id": msg.get_field("MSH", 12).strip() or "2.5.1",
    }


def extract_hl7_oru_fields(msg: Hl7Message) -> dict[str, Any]:
    """Extract trigger fields from an ORU^R01 message using strictly Accession Number fields.

    Does NOT fall back to Patient ID (PID-3), Study Instance UID (ZDS-1), or parse OBX payloads.
    """
    header = extract_hl7_header(msg)

    # Strict Accession Number priority across OBR / ORC accession & order identifier fields.
    accession_number = (
        msg.get_component("OBR", 20, 1).strip()  # OBR-20 Filler Field 1 (commonly Accession Number)
        or msg.get_component("OBR", 18, 1).strip()  # OBR-18 Placer Field 1
        or msg.get_component("OBR", 3, 1).strip()  # OBR-3 Filler Order Number
        or msg.get_component("OBR", 2, 1).strip()  # OBR-2 Placer Order Number
        or msg.get_component("ORC", 3, 1).strip()  # ORC-3 Filler Order Number
        or msg.get_component("ORC", 2, 1).strip()  # ORC-2 Placer Order Number
        or msg.get_field("ORC", 25).strip()  # ORC-25 Order Status Modifier / legacy fallback
    )

    obr_result_status = msg.get_field("OBR", 25).strip().upper()

    return {
        **header,
        "accession_number": accession_number,
        "obr_result_status": obr_result_status,
    }


def build_hl7_ack(
    msh_fields: dict[str, Any] | Hl7Message,
    ack_code: str = "AA",
    text_message: str = "Success",
    app_name: str = "GOSMART_GRAPHITE",
    facility: str = "GOSMART_HEALTH",
    trigger_event: str | None = None,
) -> str:
    """Construct a standard HL7 v2 ACK message with dynamic ACK^<trigger> event."""
    if isinstance(msh_fields, Hl7Message):
        header = extract_hl7_header(msh_fields)
    else:
        header = msh_fields

    ctrl_id = header.get("message_control_id") or "UNKNOWN_MSG_ID"
    recv_app = header.get("sending_application") or "SENDER"
    recv_facility = header.get("sending_facility") or "FACILITY"
    resolved_trigger = (trigger_event or header.get("trigger_event") or "R01").strip().upper()
    version_id = header.get("version_id") or "2.5.1"

    now_str = datetime.now().strftime("%Y%m%d%H%M%S")
    ack_ctrl_id = f"ACK-{ctrl_id}"

    msh = (
        f"MSH|^~\\&|{app_name}|{facility}|{recv_app}|{recv_facility}|{now_str}||"
        f"ACK^{resolved_trigger}|{ack_ctrl_id}|P|{version_id}"
    )
    msa = f"MSA|{ack_code}|{ctrl_id}|{text_message}"
    return f"{msh}\r{msa}\r"
