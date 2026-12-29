"""Unit tests for Hl7MessageRouter, Hl7MllpInstance, and Hl7MllpManager."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from gosmart_graphite.model.actor_message import FhirFetchScope
from gosmart_graphite.service.hl7_mllp_service import (
    MLLP_END_BLOCK,
    MLLP_START_BLOCK,
    Hl7DispatchContext,
    Hl7DispatchResult,
    Hl7MessageRouter,
    Hl7MllpInstance,
    Hl7MllpManager,
    build_default_hl7_router,
)


def _oru_msg(accession: str = "ACC-9001", ctrl_id: str = "MSG-9001", msg_type: str = "ORU^R01") -> str:
    obr = "|".join(["OBR", "1", "", "", "MR^MR Brain"] + [""] * 15 + [accession] + [""] * 4 + ["F"])
    return "\r".join(
        [
            f"MSH|^~\\&|RIS_A|FAC_A|GS|GS_FAC|20261229150000||{msg_type}|{ctrl_id}|P|2.5.1",
            "PID|1||PAT-1||DOE^JOHN",
            "ORC|RE||",
            obr,
            "OBX|1|TX|IMP||Ignored content||||||F",
        ]
    )


def test_oru_r01_dispatches_fire_and_forget_to_fhir_actor() -> None:
    inst = Hl7MllpInstance(
        config_id="cfg_grp_1",
        host="127.0.0.1",
        port=2575,
        group_id="grp-1",
    )
    with (
        patch("gosmart_graphite.service.hl7_mllp_service.notify_fhir") as mock_notify,
        patch("gosmart_graphite.service.hl7_mllp_service.record_audit"),
    ):
        summary, ack = inst.process_raw_message(_oru_msg(accession="ACC-777", ctrl_id="C777"))

    assert summary["status"] == "accepted"
    assert summary["ack_code"] == "AA"
    assert "ACK^R01" in ack
    assert "MSA|AA|C777|" in ack
    mock_notify.assert_called_once()
    kwargs = mock_notify.call_args.kwargs
    assert kwargs["accession_number"] == "ACC-777"
    assert kwargs["group_id"] == "grp-1"
    assert kwargs["resource_scope"] == FhirFetchScope.ORU_REPORT
    assert kwargs["trigger_source"] == "hl7:ORU^R01:C777"
    assert inst.messages_received == 1
    assert inst.messages_processed == 1
    assert inst.messages_rejected == 0


def test_oru_missing_accession_returns_ae_and_skips_notify() -> None:
    inst = Hl7MllpInstance(config_id="cfg_1", host="127.0.0.1", port=2575, group_id="grp-1")
    with (
        patch("gosmart_graphite.service.hl7_mllp_service.notify_fhir") as mock_notify,
        patch("gosmart_graphite.service.hl7_mllp_service.record_audit"),
    ):
        summary, ack = inst.process_raw_message(_oru_msg(accession="", ctrl_id="C-NO-ACC"))

    assert summary["status"] == "rejected"
    assert summary["ack_code"] == "AE"
    assert "MSA|AE|C-NO-ACC|" in ack
    mock_notify.assert_not_called()
    assert inst.messages_rejected == 1


def test_unsupported_message_type_returns_ar() -> None:
    inst = Hl7MllpInstance(
        config_id="cfg_1",
        host="127.0.0.1",
        port=2575,
        group_id="grp-1",
        allowed_message_types=["ORU^R01"],
    )
    with (
        patch("gosmart_graphite.service.hl7_mllp_service.notify_fhir") as mock_notify,
        patch("gosmart_graphite.service.hl7_mllp_service.record_audit"),
    ):
        summary, ack = inst.process_raw_message(_oru_msg(msg_type="ADT^A01", ctrl_id="ADT-1"))

    assert summary["status"] == "unsupported"
    assert summary["ack_code"] == "AR"
    assert "ACK^A01" in ack
    assert "MSA|AR|ADT-1|" in ack
    mock_notify.assert_not_called()


def test_router_supports_extensible_handlers() -> None:
    router: Hl7MessageRouter = build_default_hl7_router()
    called: list[str] = []

    def custom_handler(msg, header, context):
        called.append(context.group_id or "")
        return Hl7DispatchResult(status="accepted", ack_code="AA", ack_message="Custom OK", fields=header)

    router.register("ADT^A08", custom_handler)
    assert "ADT^A08" in router.registered_types()
    assert "ORU^R01" in router.registered_types()

    inst = Hl7MllpInstance(
        config_id="cfg_ext",
        host="127.0.0.1",
        port=2575,
        group_id="grp-ext",
        allowed_message_types=["ORU^R01", "ADT^A08"],
        router=router,
    )
    with patch("gosmart_graphite.service.hl7_mllp_service.record_audit"):
        summary, ack = inst.process_raw_message(_oru_msg(msg_type="ADT^A08", ctrl_id="ADT-8"))

    assert summary["ack_code"] == "AA"
    assert called == ["grp-ext"]
    assert "ACK^A08" in ack
    _ = Hl7DispatchContext  # ensure import stays clean


def test_mllp_tcp_framing_and_multi_group_ports() -> None:
    async def _run() -> None:
        mgr = Hl7MllpManager()
        with (
            patch("gosmart_graphite.service.hl7_mllp_service.notify_fhir") as mock_notify,
            patch("gosmart_graphite.service.hl7_mllp_service.record_audit"),
        ):
            statuses = await mgr.sync_from_configurations(
                [
                    {"id": "cfg_a", "host": "127.0.0.1", "port": 0, "group_id": "group-alpha", "enabled": True},
                    {"id": "cfg_b", "host": "127.0.0.1", "port": 0, "group_id": "group-beta", "enabled": True},
                ]
            )
            port_a = statuses[0]["port"]
            port_b = statuses[1]["port"]
            assert port_a != port_b

            # Send chunked frame to group-alpha port
            reader, writer = await asyncio.open_connection("127.0.0.1", port_a)
            frame_a = MLLP_START_BLOCK + _oru_msg(accession="ACC-A", ctrl_id="MA").encode("utf-8") + MLLP_END_BLOCK
            writer.write(frame_a[:15])
            await writer.drain()
            await asyncio.sleep(0.01)
            writer.write(frame_a[15:])
            await writer.drain()
            resp_a = await asyncio.wait_for(reader.readuntil(MLLP_END_BLOCK), timeout=2.0)
            writer.close()
            await writer.wait_closed()
            assert b"MSA|AA|MA|" in resp_a

            # Send frame to group-beta port
            reader_b, writer_b = await asyncio.open_connection("127.0.0.1", port_b)
            frame_b = MLLP_START_BLOCK + _oru_msg(accession="ACC-B", ctrl_id="MB").encode("utf-8") + MLLP_END_BLOCK
            writer_b.write(frame_b)
            await writer_b.drain()
            resp_b = await asyncio.wait_for(reader_b.readuntil(MLLP_END_BLOCK), timeout=2.0)
            writer_b.close()
            await writer_b.wait_closed()
            assert b"MSA|AA|MB|" in resp_b

            await mgr.stop_all()

            assert mock_notify.call_count == 2
            calls = [c.kwargs for c in mock_notify.call_args_list]
            assert {"accession_number": "ACC-A", "group_id": "group-alpha"}.items() <= calls[0].items()
            assert {"accession_number": "ACC-B", "group_id": "group-beta"}.items() <= calls[1].items()

    asyncio.run(_run())
