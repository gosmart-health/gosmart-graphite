"""Unit tests for the zero-dependency HL7 v2 parser and ORU^R01 extractor."""

from __future__ import annotations

import pytest

from gosmart_graphite.service.hl7_parser import (
    build_hl7_ack,
    extract_hl7_header,
    extract_hl7_oru_fields,
    parse_hl7_message,
)


def _sample_oru(
    *,
    msg_type: str = "ORU^R01",
    ctrl_id: str = "MSG001",
    pid_3: str = "PAT-9999",
    orc_2: str = "",
    orc_3: str = "",
    obr_2: str = "",
    obr_3: str = "",
    obr_18: str = "",
    obr_20: str = "ACC-12345",
    obr_25: str = "F",
    line_sep: str = "\r",
) -> str:
    msh = f"MSH|^~\\&|RIS|HOSP|GOSMART_GRAPHITE|GOSMART_HEALTH|20261229150000||{msg_type}|{ctrl_id}|P|2.5.1"
    pid = f"PID|1||{pid_3}^^^MRN||DOE^JANE||19800101|F"
    orc = f"ORC|RE|{orc_2}|{orc_3}"
    obr_fields = ["OBR", "1", obr_2, obr_3, "CT^CT Chest"] + [""] * 13
    # index 18 = OBR-18, index 20 = OBR-20, index 25 = OBR-25
    obr_fields.append(obr_18)  # 18
    obr_fields.append("")  # 19
    obr_fields.append(obr_20)  # 20
    obr_fields.extend([""] * 4)  # 21..24
    obr_fields.append(obr_25)  # 25
    obr = "|".join(obr_fields)
    obx = "OBX|1|TX|IMP^Impression||Normal chest CT||||||F"
    zds = "ZDS|1.2.840.113619.2.55.3.12345^100^Application^DICOM"
    return line_sep.join([msh, pid, orc, obr, obx, zds])


@pytest.mark.parametrize("line_sep", ["\r", "\n", "\r\n"])
def test_parse_hl7_line_endings(line_sep: str) -> None:
    raw = _sample_oru(line_sep=line_sep)
    msg = parse_hl7_message(raw)
    header = extract_hl7_header(msg)
    assert header["message_type"] == "ORU^R01"
    assert header["trigger_event"] == "R01"
    assert header["message_control_id"] == "MSG001"
    assert header["sending_application"] == "RIS"
    assert header["sending_facility"] == "HOSP"


def test_parse_rejects_empty_and_non_msh() -> None:
    with pytest.raises(ValueError, match="Empty HL7"):
        parse_hl7_message("   \r\n  ")
    with pytest.raises(ValueError, match="must begin with MSH"):
        parse_hl7_message("PID|1||12345")


def test_oru_accession_priority() -> None:
    assert (
        extract_hl7_oru_fields(
            parse_hl7_message(
                _sample_oru(obr_20="OBR20", obr_18="OBR18", obr_3="OBR3", obr_2="OBR2", orc_3="ORC3", orc_2="ORC2")
            )
        )["accession_number"]
        == "OBR20"
    )
    assert (
        extract_hl7_oru_fields(
            parse_hl7_message(
                _sample_oru(obr_20="", obr_18="OBR18^SYS", obr_3="OBR3", obr_2="OBR2", orc_3="ORC3", orc_2="ORC2")
            )
        )["accession_number"]
        == "OBR18"
    )
    assert (
        extract_hl7_oru_fields(
            parse_hl7_message(_sample_oru(obr_20="", obr_18="", obr_3="OBR3", obr_2="OBR2", orc_3="ORC3", orc_2="ORC2"))
        )["accession_number"]
        == "OBR3"
    )
    assert (
        extract_hl7_oru_fields(
            parse_hl7_message(_sample_oru(obr_20="", obr_18="", obr_3="", obr_2="OBR2", orc_3="ORC3", orc_2="ORC2"))
        )["accession_number"]
        == "OBR2"
    )
    assert (
        extract_hl7_oru_fields(
            parse_hl7_message(_sample_oru(obr_20="", obr_18="", obr_3="", obr_2="", orc_3="ORC3", orc_2="ORC2"))
        )["accession_number"]
        == "ORC3"
    )
    assert (
        extract_hl7_oru_fields(
            parse_hl7_message(_sample_oru(obr_20="", obr_18="", obr_3="", obr_2="", orc_3="", orc_2="ORC2"))
        )["accession_number"]
        == "ORC2"
    )


def test_oru_ignores_patient_id_study_uid_and_obx() -> None:
    raw = _sample_oru(pid_3="PAT-ONLY", obr_20="", obr_18="", obr_3="", obr_2="", orc_3="", orc_2="")
    fields = extract_hl7_oru_fields(parse_hl7_message(raw))
    assert fields["accession_number"] == ""
    assert "patient_id" not in fields
    assert "study_uid" not in fields
    assert "obx" not in fields
    assert fields["obr_result_status"] == "F"


def test_build_hl7_ack_dynamic_trigger() -> None:
    header = {
        "message_control_id": "CTRL-42",
        "sending_application": "EXT_RIS",
        "sending_facility": "EXT_FAC",
        "trigger_event": "R01",
        "version_id": "2.5.1",
    }
    ack = build_hl7_ack(header, ack_code="AA", text_message="Queued", app_name="GS_APP", facility="GS_FAC")
    assert "MSH|^~\\&|GS_APP|GS_FAC|EXT_RIS|EXT_FAC|" in ack
    assert "|ACK^R01|ACK-CTRL-42|P|2.5.1" in ack
    assert "MSA|AA|CTRL-42|Queued\r" in ack
