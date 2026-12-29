"""Non-blocking asyncio MLLP TCP server manager with flexible HL7 v2 handler registry."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Sequence

from gosmart_graphite.actor.audit_actor import record_audit
from gosmart_graphite.actor.fhir_actor import notify_fhir
from gosmart_graphite.core.config import get_settings
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.model.actor_message import FhirFetchScope
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.service.hl7_parser import (
    Hl7Message,
    build_hl7_ack,
    extract_hl7_header,
    extract_hl7_oru_fields,
    parse_hl7_message,
)

logger = get_logger("gosmart_gs.hl7_mllp")

# MLLP Framing Bytes
MLLP_START_BLOCK = b"\x0b"  # <SB> (Vertical Tab 0x0B)
MLLP_END_BLOCK = b"\x1c\r"  # <EB><CR> (File Separator 0x1C + Carriage Return 0x0D)


@dataclass
class Hl7DispatchContext:
    """Per-listener routing context passed to registered HL7 message handlers."""

    config_id: str
    group_id: Optional[str]
    app_name: str
    facility: str
    port: int
    allowed_message_types: frozenset[str] = field(default_factory=lambda: frozenset({"ORU^R01"}))


@dataclass
class Hl7DispatchResult:
    """Outcome of dispatching a single HL7 message through a registered handler."""

    status: str  # e.g. "accepted", "rejected", "unsupported"
    ack_code: str  # "AA", "AE", or "AR"
    ack_message: str
    fields: dict[str, Any] = field(default_factory=dict)


Hl7HandlerFunc = Callable[[Hl7Message, dict[str, str], Hl7DispatchContext], Hl7DispatchResult]


def handle_oru_r01_trigger(
    msg: Hl7Message,
    header: dict[str, str],
    context: Hl7DispatchContext,
) -> Hl7DispatchResult:
    """Handle ORU^R01 strictly as a fire-and-forget Accession Number trigger for FhirActor."""
    fields = extract_hl7_oru_fields(msg)
    accession_number = fields.get("accession_number", "")
    msg_ctrl_id = header.get("message_control_id", "UNKNOWN_MSG_ID")
    sending_app = header.get("sending_application") or context.app_name

    if not accession_number:
        err_msg = "Rejected ORU^R01: missing required Accession Number in OBR/ORC"
        logger.warning(
            "hl7_oru_missing_accession",
            config_id=context.config_id,
            group_id=context.group_id,
            message_control_id=msg_ctrl_id,
            sending_app=sending_app,
        )
        record_audit(
            action=AuditAction.HL7_MESSAGE_REJECTED,
            actor_id=f"hl7:{sending_app}",
            actor=sending_app,
            target_id=f"group:{context.group_id}" if context.group_id else None,
            target=f"HL7 port={context.port}",
            status_code=422,
            status_message=err_msg,
            severity="WARNING",
            result="Rejected due to missing Accession Number",
            details={
                "message_type": header.get("message_type"),
                "message_control_id": msg_ctrl_id,
                "config_id": context.config_id,
            },
        )
        return Hl7DispatchResult(
            status="rejected",
            ack_code="AE",
            ack_message=err_msg,
            fields=fields,
        )

    trigger_source = f"hl7:{header.get('message_type') or 'ORU^R01'}:{msg_ctrl_id}"
    notify_fhir(
        accession_number=accession_number,
        group_id=context.group_id,
        acted_by=f"hl7:{sending_app}",
        resource_scope=FhirFetchScope.ORU_REPORT,
        trigger_source=trigger_source,
    )

    logger.info(
        "hl7_oru_trigger_dispatched",
        config_id=context.config_id,
        group_id=context.group_id,
        accession_number=accession_number,
        obr_result_status=fields.get("obr_result_status"),
        message_control_id=msg_ctrl_id,
        sending_app=sending_app,
        trigger_source=trigger_source,
    )
    record_audit(
        action=AuditAction.HL7_FHIR_TRIGGER_DISPATCHED,
        actor_id=f"hl7:{sending_app}",
        actor=sending_app,
        target_id=f"accession:{accession_number}",
        target=f"Accession {accession_number}",
        status_code=200,
        status_message="ORU^R01 trigger accepted and queued for FHIR import",
        severity="INFO",
        result="Dispatched fire-and-forget FhirIngestionMessage (oru_report)",
        details={
            "message_type": header.get("message_type"),
            "message_control_id": msg_ctrl_id,
            "accession_number": accession_number,
            "obr_result_status": fields.get("obr_result_status"),
            "group_id": context.group_id,
            "config_id": context.config_id,
            "resource_scope": FhirFetchScope.ORU_REPORT.value,
        },
    )

    return Hl7DispatchResult(
        status="accepted",
        ack_code="AA",
        ack_message=f"ORU^R01 trigger accepted and queued for accession '{accession_number}'",
        fields=fields,
    )


class Hl7MessageRouter:
    """Extensible registry mapping HL7 MSH-9 message types to handler callables."""

    def __init__(self) -> None:
        self._handlers: dict[str, Hl7HandlerFunc] = {}

    def register(self, message_type: str, handler: Hl7HandlerFunc) -> None:
        """Register a handler for a normalized HL7 message type (e.g. 'ORU^R01')."""
        key = message_type.strip().upper()
        if not key:
            raise ValueError("message_type must be a non-empty string")
        self._handlers[key] = handler

    def unregister(self, message_type: str) -> None:
        self._handlers.pop(message_type.strip().upper(), None)

    def registered_types(self) -> list[str]:
        return sorted(self._handlers.keys())

    def dispatch(
        self,
        msg: Hl7Message,
        header: dict[str, str],
        context: Hl7DispatchContext,
    ) -> Hl7DispatchResult:
        msg_type = (header.get("message_type") or "").strip().upper()
        if not msg_type:
            return Hl7DispatchResult(
                status="rejected",
                ack_code="AE",
                ack_message="Missing MSH-9 message type",
                fields=dict(header),
            )

        if context.allowed_message_types and "*" not in context.allowed_message_types:
            if msg_type not in context.allowed_message_types:
                return Hl7DispatchResult(
                    status="unsupported",
                    ack_code="AR",
                    ack_message=f"Message type '{msg_type}' is not allowed on this listener",
                    fields=dict(header),
                )

        handler = self._handlers.get(msg_type)
        if handler is None:
            return Hl7DispatchResult(
                status="unsupported",
                ack_code="AR",
                ack_message=f"Unsupported HL7 message type: '{msg_type}'",
                fields=dict(header),
            )

        return handler(msg, header, context)


def build_default_hl7_router() -> Hl7MessageRouter:
    """Create the default HL7 message router with ORU^R01 registered."""
    router = Hl7MessageRouter()
    router.register("ORU^R01", handle_oru_r01_trigger)
    return router


class Hl7MllpInstance:
    """Single non-blocking asyncio MLLP TCP listener bound to a dedicated group port."""

    def __init__(
        self,
        *,
        config_id: str,
        host: str,
        port: int,
        group_id: Optional[str] = None,
        app_name: str = "GOSMART_GRAPHITE",
        facility: str = "GOSMART_HEALTH",
        allowed_message_types: Optional[Sequence[str]] = None,
        router: Optional[Hl7MessageRouter] = None,
    ) -> None:
        self.config_id = config_id
        self.host = host
        self.port = int(port)
        self.group_id = group_id
        self.app_name = app_name
        self.facility = facility
        self.allowed_message_types = frozenset(
            t.strip().upper() for t in (allowed_message_types or ["ORU^R01"]) if t and str(t).strip()
        ) or frozenset({"ORU^R01"})
        self.router = router or build_default_hl7_router()

        self.server: Optional[asyncio.Server] = None
        self.bound_port: Optional[int] = None
        self.is_running: bool = False
        self.messages_received: int = 0
        self.messages_processed: int = 0
        self.messages_rejected: int = 0
        self.last_message_at: Optional[str] = None

    def _build_context(self) -> Hl7DispatchContext:
        return Hl7DispatchContext(
            config_id=self.config_id,
            group_id=self.group_id,
            app_name=self.app_name,
            facility=self.facility,
            port=self.bound_port if self.bound_port is not None else self.port,
            allowed_message_types=self.allowed_message_types,
        )

    def process_raw_message(self, raw_text: str) -> tuple[dict[str, Any], str]:
        """Parse and dispatch a raw HL7 message string, returning (summary, ack_string)."""
        self.messages_received += 1
        self.last_message_at = datetime.now(timezone.utc).isoformat()
        logger.debug("hl7_raw_message_received", config_id=self.config_id, raw_payload=raw_text)

        try:
            msg = parse_hl7_message(raw_text)
            header = extract_hl7_header(msg)
        except Exception as exc:
            self.messages_rejected += 1
            err_msg = f"Failed to parse HL7 message: {exc!s}"
            logger.error("hl7_message_parse_failed", config_id=self.config_id, error=str(exc))
            ack = build_hl7_ack(
                {"message_control_id": "UNKNOWN"},
                ack_code="AE",
                text_message=err_msg,
                app_name=self.app_name,
                facility=self.facility,
            )
            return {"status": "rejected", "error": err_msg, "fields": {"message_control_id": "UNKNOWN"}}, ack

        sending_app = header.get("sending_application") or "SENDER"
        record_audit(
            action=AuditAction.HL7_MESSAGE_RECEIVED,
            actor_id=f"hl7:{sending_app}",
            actor=sending_app,
            target_id=f"group:{self.group_id}" if self.group_id else None,
            target=f"HL7 port={self.port}",
            status_code=200,
            status_message=f"Received {header.get('message_type') or 'UNKNOWN'}",
            severity="INFO",
            result="HL7 message parsed",
            details={
                "message_type": header.get("message_type"),
                "message_control_id": header.get("message_control_id"),
                "config_id": self.config_id,
                "group_id": self.group_id,
            },
        )

        context = self._build_context()
        result = self.router.dispatch(msg, header, context)
        if result.ack_code == "AA":
            self.messages_processed += 1
        else:
            self.messages_rejected += 1

        ack = build_hl7_ack(
            header,
            ack_code=result.ack_code,
            text_message=result.ack_message,
            app_name=self.app_name,
            facility=self.facility,
            trigger_event=header.get("trigger_event") or "R01",
        )
        return {
            "status": result.status,
            "ack_code": result.ack_code,
            "message": result.ack_message,
            "fields": result.fields,
            "config_id": self.config_id,
            "group_id": self.group_id,
        }, ack

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Handle an incoming plain MLLP TCP connection."""
        peer = writer.get_extra_info("peername")
        logger.info("hl7_client_connected", config_id=self.config_id, port=self.bound_port or self.port, peer=peer)

        buffer = bytearray()
        try:
            while not reader.at_eof():
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buffer.extend(chunk)

                while True:
                    sb_idx = buffer.find(MLLP_START_BLOCK)
                    if sb_idx == -1:
                        buffer.clear()
                        break

                    eb_idx = buffer.find(MLLP_END_BLOCK, sb_idx + 1)
                    if eb_idx == -1:
                        if sb_idx > 0:
                            buffer = buffer[sb_idx:]
                        break

                    payload_bytes = buffer[sb_idx + 1 : eb_idx]
                    buffer = buffer[eb_idx + len(MLLP_END_BLOCK) :]

                    raw_text = payload_bytes.decode("utf-8", errors="replace")
                    _, ack_str = self.process_raw_message(raw_text)
                    ack_frame = MLLP_START_BLOCK + ack_str.encode("utf-8") + MLLP_END_BLOCK
                    writer.write(ack_frame)
                    await writer.drain()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("hl7_client_connection_error", config_id=self.config_id, peer=peer, error=str(exc))
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            logger.info("hl7_client_disconnected", config_id=self.config_id, peer=peer)

    async def start(self) -> dict[str, Any]:
        """Start the MLLP TCP listener."""
        if self.is_running and self.server:
            return self.get_status()

        self.server = await asyncio.start_server(
            self._handle_client,
            host=self.host,
            port=self.port,
        )
        sockets = self.server.sockets or []
        if sockets:
            sockname = sockets[0].getsockname()
            if isinstance(sockname, tuple) and len(sockname) >= 2:
                self.bound_port = int(sockname[1])
        self.is_running = True
        logger.info(
            "hl7_mllp_listener_started",
            config_id=self.config_id,
            group_id=self.group_id,
            host=self.host,
            port=self.bound_port if self.bound_port is not None else self.port,
            app_name=self.app_name,
            facility=self.facility,
        )
        return self.get_status()

    async def stop(self) -> dict[str, Any]:
        """Stop the MLLP TCP listener."""
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        self.is_running = False
        logger.info(
            "hl7_mllp_listener_stopped",
            config_id=self.config_id,
            port=self.bound_port if self.bound_port is not None else self.port,
        )
        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        return {
            "config_id": self.config_id,
            "group_id": self.group_id,
            "is_running": self.is_running,
            "host": self.host,
            "port": self.bound_port if self.bound_port is not None else self.port,
            "app_name": self.app_name,
            "facility": self.facility,
            "allowed_message_types": sorted(self.allowed_message_types),
            "messages_received": self.messages_received,
            "messages_processed": self.messages_processed,
            "messages_rejected": self.messages_rejected,
            "last_message_at": self.last_message_at,
        }


class Hl7MllpManager:
    """Manages per-group Hl7MllpInstance TCP listeners and message routing."""

    def __init__(self, router: Optional[Hl7MessageRouter] = None) -> None:
        self.router = router or build_default_hl7_router()
        self._instances: Dict[str, Hl7MllpInstance] = {}

    def _build_default_config(self, group_id: Optional[str] = None) -> dict[str, Any]:
        settings = get_settings()
        return {
            "id": f"default_hl7_{settings.HL7_PORT}",
            "host": settings.HL7_HOST,
            "port": settings.HL7_PORT,
            "app_name": settings.HL7_APP_NAME,
            "facility": settings.HL7_FACILITY,
            "enabled": True,
            "group_id": group_id,
            "allowed_message_types": ["ORU^R01"],
        }

    async def start_for_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """Start or restart an MLLP listener for a configuration dictionary."""
        cid = str(cfg.get("id") or f"hl7_{cfg.get('port')}")
        host = str(cfg.get("host") or "0.0.0.0")
        port = int(cfg["port"])
        group_id = cfg.get("group_id")
        if not group_id and cfg.get("group_ids"):
            group_id = cfg["group_ids"][0]
        app_name = str(cfg.get("app_name") or get_settings().HL7_APP_NAME)
        facility = str(cfg.get("facility") or get_settings().HL7_FACILITY)
        allowed_types = cfg.get("allowed_message_types") or ["ORU^R01"]

        existing = self._instances.get(cid)
        if existing:
            same_binding = (
                existing.is_running
                and existing.host == host
                and existing.port == port
                and existing.group_id == group_id
                and existing.app_name == app_name
                and existing.facility == facility
            )
            if same_binding:
                return existing.get_status()
            await existing.stop()

        instance = Hl7MllpInstance(
            config_id=cid,
            host=host,
            port=port,
            group_id=group_id,
            app_name=app_name,
            facility=facility,
            allowed_message_types=allowed_types,
            router=self.router,
        )
        status = await instance.start()
        self._instances[cid] = instance
        return status

    async def stop_for_config(self, config_id: str) -> Optional[dict[str, Any]]:
        """Stop and remove a specific listener instance."""
        instance = self._instances.pop(config_id, None)
        if not instance:
            return None
        return await instance.stop()

    async def sync_from_configurations(self, configs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Synchronize running MLLP listeners with a list of active configuration dicts."""
        active_ids: set[str] = set()
        statuses: list[dict[str, Any]] = []

        for cfg in configs:
            if not cfg.get("enabled", True):
                continue
            cid = str(cfg.get("id") or f"hl7_{cfg.get('port')}")
            active_ids.add(cid)
            statuses.append(await self.start_for_config(cfg))

        stale_ids = [cid for cid in list(self._instances.keys()) if cid not in active_ids]
        for cid in stale_ids:
            await self.stop_for_config(cid)

        return statuses

    async def stop_all(self) -> None:
        """Stop all active MLLP listeners."""
        instances = list(self._instances.values())
        self._instances.clear()
        for inst in instances:
            try:
                await inst.stop()
            except Exception as exc:
                logger.warning("hl7_stop_all_error", config_id=inst.config_id, error=str(exc))

    def get_instance(self, config_id: str) -> Optional[Hl7MllpInstance]:
        return self._instances.get(config_id)

    def get_instance_for_group(self, group_id: Optional[str]) -> Optional[Hl7MllpInstance]:
        if group_id:
            for inst in self._instances.values():
                if inst.group_id == group_id:
                    return inst
        if len(self._instances) == 1:
            return next(iter(self._instances.values()))
        return None

    def process_raw_message(
        self,
        raw_text: str,
        group_id: Optional[str] = None,
        config_id: Optional[str] = None,
    ) -> tuple[dict[str, Any], str]:
        """Process a raw HL7 message via a matching listener or transient simulation instance."""
        instance: Optional[Hl7MllpInstance] = None
        if config_id:
            instance = self._instances.get(config_id)
        if instance is None:
            instance = self.get_instance_for_group(group_id)
        if instance is not None:
            return instance.process_raw_message(raw_text)

        # Transient simulation instance (does not open a socket)
        settings = get_settings()
        sim = Hl7MllpInstance(
            config_id=config_id or "simulation",
            host=settings.HL7_HOST,
            port=settings.HL7_PORT,
            group_id=group_id,
            app_name=settings.HL7_APP_NAME,
            facility=settings.HL7_FACILITY,
            allowed_message_types=self.router.registered_types() or ["ORU^R01"],
            router=self.router,
        )
        return sim.process_raw_message(raw_text)

    def get_status(self) -> dict[str, Any]:
        listeners = [inst.get_status() for inst in self._instances.values()]
        return {
            "is_running": any(item["is_running"] for item in listeners),
            "listener_count": len(listeners),
            "registered_message_types": self.router.registered_types(),
            "listeners": listeners,
        }


hl7_mllp_manager = Hl7MllpManager()
