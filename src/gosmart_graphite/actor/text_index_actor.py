"""Pykka background actor for indexing searchable domain text as :SearchDocument nodes in Neo4j."""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

import pykka
from fhir.resources.R4B.diagnosticreport import DiagnosticReport
from pydantic import ValidationError

from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.model.actor_message import TextIndexMessage, TextIndexMethod
from gosmart_graphite.model.auth import Group
from gosmart_graphite.model.result import STATUS_OK
from gosmart_graphite.service.diagnostic_report_service import DiagnosticReportService

logger = get_logger("gosmart_gs.text_index_actor")

TextIndexMethodHandler = Callable[[TextIndexMessage], Dict[str, Any]]


class TextIndexActor(pykka.ThreadingActor):
    """Pykka Actor for extracting and indexing searchable text in Neo4j's Lucene FULLTEXT index.

    Dispatches incoming :class:`TextIndexMessage` payloads according to ``message.method``:
    - ``TextIndexMethod.DIAGNOSTIC_REPORT`` (default): Parses a FHIR R4B
      ``DiagnosticReport`` into findings/conclusion sections and atomically registers
      model-agnostic ``:SearchDocument`` nodes and ``:HAS_TEXT`` links via
      :class:`DiagnosticReportService`. No LLM or embedding computation is performed.

    Additional indexing methods or resource handlers can be registered via
    ``method_handlers`` or added to :class:`TextIndexMethod`.
    """

    use_daemon_thread = True

    def __init__(
        self,
        diagnostic_report_service: Optional[DiagnosticReportService] = None,
        method_handlers: Optional[Dict[str, TextIndexMethodHandler]] = None,
    ) -> None:
        super().__init__()
        self.processed_count: int = 0
        self.last_status: str = "INITIALIZED"
        self._diagnostic_report_service: Optional[DiagnosticReportService] = diagnostic_report_service
        self._method_handlers: Dict[str, TextIndexMethodHandler] = {
            str(TextIndexMethod.DIAGNOSTIC_REPORT): self._index_diagnostic_report,
        }
        if method_handlers:
            for key, handler in method_handlers.items():
                self._method_handlers[str(key)] = handler

    def on_start(self) -> None:
        logger.info("text_index_actor_started", actor_urn=self.actor_ref.actor_urn)

    def on_stop(self) -> None:
        logger.info("text_index_actor_stopped", actor_urn=self.actor_ref.actor_urn)

    def _get_diagnostic_report_service(self) -> DiagnosticReportService:
        svc = self._diagnostic_report_service
        if svc is None:
            svc = DiagnosticReportService()
            self._diagnostic_report_service = svc
        return svc

    def _resolve_group_context(
        self,
        msg: TextIndexMessage,
        svc: DiagnosticReportService,
    ) -> Optional[Group]:
        """Return explicit group_context if supplied, or best-effort resolve from group_id."""
        if msg.group_context is not None:
            return msg.group_context
        if not msg.group_id:
            return None
        try:
            grp_data = svc.group_service.resolve_target_group_sync(
                identifier=msg.group_id,
                test_id=msg.test_id,
            )
            if isinstance(grp_data, Group):
                return grp_data
            if isinstance(grp_data, dict) and grp_data.get("name") and grp_data.get("code"):
                return Group(**grp_data)
        except Exception as exc:
            logger.warning(
                "text_index_actor_group_id_resolve_failed",
                group_id=msg.group_id,
                test_id=msg.test_id,
                error=str(exc),
            )
        return None

    @staticmethod
    def _coerce_diagnostic_report(resource: Any) -> DiagnosticReport:
        """Validate/coerce a FHIR R4B DiagnosticReport instance or dict payload."""
        if isinstance(resource, DiagnosticReport):
            return resource
        if isinstance(resource, dict):
            return DiagnosticReport.model_validate(resource)
        raise ValueError(f"Expected FHIR R4B DiagnosticReport instance or dict payload, got {type(resource).__name__}.")

    def _index_diagnostic_report(self, msg: TextIndexMessage) -> Dict[str, Any]:
        """Parse a DiagnosticReport and persist its text sections as :SearchDocument nodes."""
        report = self._coerce_diagnostic_report(msg.resource)
        report_id = getattr(report, "id", None)
        svc = self._get_diagnostic_report_service()
        group_context = self._resolve_group_context(msg, svc)

        report_texts = svc.parse_diagnostic_report(report, group_context=group_context)
        reg_res = svc.register_report_texts(
            report_texts,
            test_id=msg.test_id,
            acted_by=msg.acted_by,
        )
        if reg_res.status != STATUS_OK:
            logger.warning(
                "text_index_actor_register_failed",
                method=str(msg.method),
                report_id=report_id,
                status=reg_res.status,
                message=reg_res.message,
                group_id=msg.group_id,
                test_id=msg.test_id,
            )
            return {
                "success": False,
                "method": str(msg.method),
                "report_id": report_id,
                "status": f"REGISTER_FAILED:{reg_res.status}",
                "status_code": reg_res.status,
                "error": reg_res.message,
            }

        registered = reg_res.value or []
        document_ids = [doc.id for doc in registered]
        logger.info(
            "text_index_actor_diagnostic_report_indexed",
            method=str(msg.method),
            report_id=report_id,
            group_id=report_texts.group_context.id if report_texts.group_context else msg.group_id,
            test_id=msg.test_id,
            registered_count=len(registered),
            document_ids=document_ids,
        )
        return {
            "success": True,
            "method": str(msg.method),
            "report_id": report_id,
            "status": "SUCCESS",
            "status_code": reg_res.status,
            "registered_count": len(registered),
            "document_ids": document_ids,
            "message": reg_res.message,
        }

    def on_receive(self, message: Any) -> Any:
        """Handle incoming TextIndexMessage (or control/dict payload)."""
        if isinstance(message, TextIndexMessage):
            idx_msg = message
        elif isinstance(message, dict):
            msg_type = message.get("type")
            if msg_type == "PING":
                return {"status": "PONG", "processed_count": self.processed_count}
            if msg_type == "STATUS":
                return {
                    "processed_count": self.processed_count,
                    "last_status": self.last_status,
                }
            try:
                idx_msg = TextIndexMessage.model_validate(message)
            except ValidationError as exc:
                logger.warning("text_index_actor_invalid_message", error=str(exc))
                return {"success": False, "error": f"Invalid TextIndexMessage: {exc}"}
        else:
            logger.warning("text_index_actor_unsupported_message_type", msg_type=type(message).__name__)
            return {"success": False, "error": f"Unsupported message type: {type(message).__name__}"}

        method_key = str(idx_msg.method)
        handler = self._method_handlers.get(method_key)
        if handler is None:
            logger.warning("text_index_actor_unknown_method", method=method_key)
            self.last_status = f"UNSUPPORTED_METHOD:{method_key}"
            self.processed_count += 1
            return {"success": False, "method": method_key, "error": f"Unsupported text index method: {method_key}"}

        try:
            outcome = handler(idx_msg)
        except Exception as exc:
            logger.error(
                "text_index_actor_processing_failed",
                method=method_key,
                group_id=idx_msg.group_id,
                test_id=idx_msg.test_id,
                error=str(exc),
                exc_info=True,
            )
            self.last_status = f"ERROR: {exc}"
            self.processed_count += 1
            return {"success": False, "method": method_key, "error": str(exc)}

        self.last_status = str(outcome.get("status", "SUCCESS" if outcome.get("success") else "ERROR"))
        self.processed_count += 1
        return outcome


# Global Actor Reference management
# noinspection DuplicatedCode
_text_index_actor_ref: Optional[pykka.ActorRef] = None


def get_text_index_actor() -> pykka.ActorRef | None:
    """Get or start the singleton TextIndexActor."""
    global _text_index_actor_ref
    if _text_index_actor_ref is None or not _text_index_actor_ref.is_alive():
        _text_index_actor_ref = TextIndexActor.start()
    return _text_index_actor_ref


def stop_text_index_actor() -> None:
    """Stop the TextIndexActor if running."""
    global _text_index_actor_ref
    if _text_index_actor_ref is not None and _text_index_actor_ref.is_alive():
        _text_index_actor_ref.stop()
        _text_index_actor_ref = None


def notify_text_index(
    resource: Any,
    *,
    group_context: Optional[Group] = None,
    group_id: Optional[str] = None,
    test_id: Optional[str] = None,
    method: TextIndexMethod = TextIndexMethod.DIAGNOSTIC_REPORT,
    acted_by: str = "text_index_actor",
) -> None:
    """Convenience fire-and-forget helper to enqueue a resource for full-text indexing."""
    try:
        actor_ref = get_text_index_actor()
        if actor_ref:
            actor_ref.tell(
                TextIndexMessage(
                    method=method,
                    resource=resource,
                    group_context=group_context,
                    group_id=group_id,
                    test_id=test_id,
                    acted_by=acted_by,
                )
            )
    except Exception as exc:
        logger.error(
            "notify_text_index_failed",
            method=str(method),
            group_id=group_id,
            test_id=test_id,
            error=str(exc),
            exc_info=True,
        )
