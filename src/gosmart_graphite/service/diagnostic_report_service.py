import base64
import re
from typing import Any, LiteralString, Optional, Tuple

from fhir.resources.R4B.diagnosticreport import DiagnosticReport
from pydantic import BaseModel, Field, ValidationError

from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.db.neo4j import Neo4jClient, neo4j_client
from gosmart_graphite.model import Group, Result
from gosmart_graphite.model.fhir import DiagnosticReportNode, EncounterNode
from gosmart_graphite.model.result import (
    STATUS_BAD_DATA,
    STATUS_INTERNAL_ERROR,
    STATUS_OK,
)
from gosmart_graphite.model.search_document import (
    DiagnosticReportFieldTag,
    HasTextRelation,
    SearchDocument,
)
from gosmart_graphite.service.group_service import GroupService

logger = get_logger("gosmart_gs.diagnostic_report_service")

_UPSERT_REPORT_TEXTS_CYPHER: LiteralString = """
MATCH (dr:DiagnosticReport {id: $target_id})
WHERE dr.Action IS NULL OR dr.Action <> 'DELETE'
WITH dr
UNWIND $items AS item
MERGE (d:SearchDocument {id: item.doc.id})
ON CREATE SET
    d.text = item.doc.text,
    d.targetFieldTag = item.doc.targetFieldTag,
    d.test_id = item.doc.test_id,
    d.Action = 'CREATE',
    d.ActedAt = datetime({timezone: 'UTC'}),
    d.ActedBy = $acted_by,
    d.CreatedAt = datetime({timezone: 'UTC'}),
    d.ExpiresAt = CASE WHEN item.doc.ExpiresAt IS NOT NULL THEN datetime(item.doc.ExpiresAt) ELSE null END
ON MATCH SET
    d.text = item.doc.text,
    d.targetFieldTag = item.doc.targetFieldTag,
    d.test_id = coalesce(item.doc.test_id, d.test_id),
    d.Action = 'UPDATE',
    d.ActedAt = datetime({timezone: 'UTC'}),
    d.ActedBy = $acted_by,
    d.UpdatedAt = datetime({timezone: 'UTC'}),
    d.ExpiresAt = CASE WHEN item.doc.ExpiresAt IS NOT NULL THEN datetime(item.doc.ExpiresAt) ELSE d.ExpiresAt END
MERGE (dr)-[r:HAS_TEXT {id: item.rel.id}]->(d)
ON CREATE SET
    r.aspect = item.rel.aspect,
    r.test_id = item.rel.test_id,
    r.Action = 'CREATE',
    r.ActedAt = datetime({timezone: 'UTC'}),
    r.ActedBy = $acted_by,
    r.CreatedAt = datetime({timezone: 'UTC'}),
    r.ExpiresAt = CASE WHEN item.rel.ExpiresAt IS NOT NULL THEN datetime(item.rel.ExpiresAt) ELSE null END
ON MATCH SET
    r.aspect = item.rel.aspect,
    r.test_id = coalesce(item.rel.test_id, r.test_id),
    r.Action = 'UPDATE',
    r.ActedAt = datetime({timezone: 'UTC'}),
    r.ActedBy = $acted_by,
    r.UpdatedAt = datetime({timezone: 'UTC'}),
    r.ExpiresAt = CASE WHEN item.rel.ExpiresAt IS NOT NULL THEN datetime(item.rel.ExpiresAt) ELSE r.ExpiresAt END
RETURN d.id AS document_id, r.id AS relation_id, d.Action AS action
"""


class ReportTexts(BaseModel):
    report: DiagnosticReport
    group_context: Optional[Group] = Field(default=None)
    hasText: bool = Field(default=False)
    findings: str = Field(default="")
    conclusion: str = Field(default="")


class DiagnosticReportService:
    """Parses FHIR R4B DiagnosticReports and indexes their text sections as :SearchDocument nodes."""

    def __init__(
        self,
        group_service: Optional[GroupService] = None,
        client: Optional[Neo4jClient] = None,
    ) -> None:
        self.client = client or neo4j_client
        self.group_service = group_service or GroupService(client=self.client)

    @staticmethod
    def _detect_attachment_type(base64_data: str) -> Tuple[str, str]:
        """
        Detects the true MIME type of base64-encoded attachment data
        by inspecting leading magic bytes.
        If the attachment has straight text, it will return the MIME type and the decoded text.
        Otherwise, it will return the MIME type and an empty string.
        """
        if not base64_data:
            return "application/octet-stream", ""

        # Clean potential whitespace or data URI prefixes (e.g., data:application/pdf;base64,...)
        clean_b64 = re.sub(r"^data:[^;]+;base64,", "", base64_data.strip())

        # Grab the first 64 characters (yields up to 48 decoded bytes)
        sample_b64 = clean_b64[:64]

        # Pad if necessary for decoding
        padding = len(sample_b64) % 4
        if padding:
            sample_b64 += "=" * (4 - padding)

        try:
            header = base64.b64decode(sample_b64, validate=False)
        except Exception as why:
            logger.warning(f"Failed to decode base64 data: {why}")
            return "application/octet-stream", ""

        # Nothing decodable in the sample; treat as opaque binary
        if not header:
            return "application/octet-stream", ""

        # Strip UTF-8 BOM if present (\xef\xbb\xbf)
        if header.startswith(b"\xef\xbb\xbf"):
            header = header[3:]

        header_stripped = header.lstrip()

        # 1. PDF Check
        # PDF specification ISO 32000-1 allows up to 1024 bytes of header before %PDF-
        if b"%PDF-" in header[:32]:
            return "application/pdf", ""

        # 2. RTF Check
        if header_stripped.startswith(b"{\\rtf"):
            return "application/rtf", DiagnosticReportService._decode_full_text(clean_b64)

        # 3. HTML / XML Check
        header_lower = header_stripped.lower()
        if header_lower.startswith(b"<!doctype html") or header_lower.startswith(b"<html"):
            return "text/html", DiagnosticReportService._decode_full_text(clean_b64)
        if header_lower.startswith(b"<?xml"):
            return "application/xml", DiagnosticReportService._decode_full_text(clean_b64)

        # 4. Text Check (verify printable ASCII / UTF-8)
        try:
            decoded_sample = header.decode("utf-8")
            # Check for unprintable binary control characters
            if not any(ord(c) < 32 and c not in "\r\n\t\f\b" for c in decoded_sample):
                return "text/plain", DiagnosticReportService._decode_full_text(clean_b64)
        except UnicodeDecodeError as why:
            logger.warning(f"Failed to decode header as UTF-8: {why}")
            pass

        return "application/octet-stream", ""

    @staticmethod
    def _decode_full_text(clean_b64: str) -> str:
        """
        Decodes the entire base64 payload (already stripped of whitespace and
        any data URI prefix) into UTF-8 text.
        Returns an empty string if the payload cannot be decoded.
        """
        # Pad if necessary for decoding
        padding = len(clean_b64) % 4
        if padding:
            clean_b64 += "=" * (4 - padding)

        try:
            raw = base64.b64decode(clean_b64, validate=False)
            # utf-8-sig transparently strips a leading BOM if present
            return raw.decode("utf-8-sig")
        except Exception as why:
            logger.warning(f"Failed to decode full base64 payload as text: {why}")
            return ""

    @staticmethod
    def _extract_sections(report_text: ReportTexts, presentation_text: str) -> ReportTexts:
        """
        Extracts findings and conclusion sections from a presentation text.

        The presentation text is scanned for section headings (e.g. "Findings",
        "OBSERVATIONS:", "Impression") which may appear in any order, may be
        plural, cased arbitrarily and may or may not carry punctuation. Each
        section body extends from its heading up to the next heading (or the
        end of the text).

        The conclusion from ``report.conclusion`` takes precedence over any
        conclusion block found in the text. If neither a heading nor a
        conclusion can be found, the entire presentation text is treated as
        the conclusion.
        """
        findings_heading = [r"Findings?", r"Observations?"]
        conclusion_heading = [r"Conclusions?", r"Summary", r"Impressions?"]

        # Prefer the structured conclusion from the report when available.
        conclusion = ""
        if report_text.report.conclusion:
            conclusion = str(report_text.report.conclusion).strip()

        text = presentation_text or ""
        findings = ""
        matched_any_heading = False

        if text.strip():
            heading_re = re.compile(
                r"(?im)^[ \t]*(?P<kind>"
                + "|".join(findings_heading + conclusion_heading)
                + r")\b[ \t]*(?::[ \t]*|[ \t]*$)"
            )
            # noinspection RegExpUnnecessaryNonCapturingGroup
            findings_kind_re = re.compile(r"(?i)^(?:" + "|".join(findings_heading) + r")$")

            findings_parts: list[str] = []
            conclusion_parts: list[str] = []

            matches = list(heading_re.finditer(text))
            matched_any_heading = bool(matches)
            for index, match in enumerate(matches):
                body_end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
                body = text[match.end() : body_end].strip()
                kind = match.group("kind")
                if findings_kind_re.match(kind):
                    findings_parts.append(body)
                else:
                    conclusion_parts.append(body)

            findings = "\n".join(part for part in findings_parts if part).strip()
            if not conclusion:
                conclusion = "\n".join(part for part in conclusion_parts if part).strip()

        if not matched_any_heading and not conclusion:
            conclusion = text.strip()

        return ReportTexts(
            report=report_text.report,
            group_context=report_text.group_context,
            hasText=bool(text.strip() or conclusion),
            findings=findings,
            conclusion=conclusion,
        )

    @staticmethod
    def _extract_encounter_resource_id(report: DiagnosticReport) -> Optional[str]:
        """Extract the FHIR Encounter resource ID from DiagnosticReport.encounter, if present."""
        encounter_ref = getattr(report, "encounter", None)
        if encounter_ref is None:
            return None
        ref_str = getattr(encounter_ref, "reference", None)
        if isinstance(ref_str, str) and ref_str.strip():
            tail = ref_str.strip().rstrip("/").split("/")[-1]
            return tail if tail else None
        ref_id = getattr(encounter_ref, "id", None)
        if isinstance(ref_id, str) and ref_id.strip():
            return ref_id.strip()
        return None

    def _resolve_report_group(
        self,
        report: DiagnosticReport,
        test_id: Optional[str] = None,
    ) -> Group:
        """Resolve the nearest active Group for a DiagnosticReport, falling back to LostAndFound."""
        report_id = getattr(report, "id", None)
        clean_report_id = report_id.strip() if isinstance(report_id, str) else ""
        if clean_report_id:
            dr_node_id = DiagnosticReportNode(
                resource_id=clean_report_id,
                resource="{}",
                test_id=test_id,
            ).id
            resolved = self.group_service.my_group_sync(
                dr_node_id,
                return_lost_and_found_group=False,
            )
            if resolved is not None:
                return resolved

        enc_res_id = self._extract_encounter_resource_id(report)
        if enc_res_id:
            enc_node_id = EncounterNode(
                resource_id=enc_res_id,
                resource="{}",
                test_id=test_id,
            ).id
            resolved = self.group_service.my_group_sync(
                enc_node_id,
                return_lost_and_found_group=False,
            )
            if resolved is not None:
                return resolved

        fallback = self.group_service.group_or_lost_and_found(None)
        logger.warning(
            "diagnostic_report_group_not_found_using_lost_and_found",
            diagnostic_report_id=clean_report_id or None,
            encounter_id=enc_res_id,
            lost_and_found_group_id=fallback.id,
        )
        return fallback

    def ensure_group_context(
        self,
        report_texts: ReportTexts,
        *,
        test_id: Optional[str] = None,
    ) -> Result[ReportTexts]:
        """Ensure report_texts has group_context populated without any LLM_Config lookup.

        Resolves ``group_context`` via the persisted ``DiagnosticReport`` node or its
        referenced ``Encounter`` node, falling back to ``LostAndFound``.
        """
        effective_test_id = test_id or (report_texts.group_context.test_id if report_texts.group_context else None)

        if report_texts.group_context is None:
            try:
                report_texts.group_context = self._resolve_report_group(
                    report_texts.report,
                    test_id=effective_test_id,
                )
            except Exception as exc:
                logger.error(
                    "diagnostic_report_group_resolution_failed",
                    diagnostic_report_id=getattr(report_texts.report, "id", None),
                    error=str(exc),
                    exc_info=True,
                )
                return Result[ReportTexts](
                    status=STATUS_INTERNAL_ERROR,
                    message=f"Failed to resolve Group context for DiagnosticReport: {exc}",
                )

        return Result[ReportTexts](status=STATUS_OK, message="Group context ensured", value=report_texts)

    def parse_diagnostic_report(
        self,
        diagnostic_report: DiagnosticReport,
        group_context: Optional[Group] = None,
    ) -> ReportTexts:
        """Parses a DiagnosticReport object into a ReportTexts object."""
        result = ReportTexts(report=diagnostic_report, group_context=group_context)
        for presented_form in diagnostic_report.presentedForm or []:
            raw_data = presented_form.data
            if isinstance(raw_data, (bytes, bytearray)):
                raw_data = base64.b64encode(raw_data).decode("ascii")
            content_type, text = self._detect_attachment_type(raw_data or "")
            if content_type == "text/plain" and text:
                return self._extract_sections(result, text)
            else:
                logger.warning(
                    f"Failed to decode base64 payload as text: {content_type} DiagnosticReport/{diagnostic_report.id}"
                )
        return self._extract_sections(result, "")

    def register_report_texts(
        self,
        report_texts: ReportTexts,
        *,
        test_id: Optional[str] = None,
        acted_by: str = "diagnostic_report_service",
    ) -> Result[list[SearchDocument]]:
        """Idempotently register parsed DiagnosticReport text sections as :SearchDocument nodes in Neo4j.

        Validates that the target persisted ``:DiagnosticReport`` node exists and is active,
        and atomically upserts each non-empty ``:SearchDocument`` node along with its
        ``(:DiagnosticReport)-[:HAS_TEXT {aspect}]->(:SearchDocument)`` relationship so Neo4j
        updates the Lucene full-text index immediately. No LLM_Config or embedding call is made.
        """
        result = Result[list[SearchDocument]]()
        raw_test_id = test_id or (report_texts.group_context.test_id if report_texts.group_context else None)
        effective_test_id = raw_test_id.strip() if isinstance(raw_test_id, str) and raw_test_id.strip() else None
        effective_acted_by = acted_by.strip() if isinstance(acted_by, str) and acted_by.strip() else "system"

        report_id = getattr(report_texts.report, "id", None)
        clean_report_id = report_id.strip() if isinstance(report_id, str) else ""
        if not clean_report_id:
            result.status = STATUS_BAD_DATA
            result.message = "DiagnosticReport.id is required to register search documents in Neo4j"
            return result

        target_node_id = DiagnosticReportNode(
            resource_id=clean_report_id,
            resource="{}",
            test_id=effective_test_id,
        ).id

        sections: list[tuple[DiagnosticReportFieldTag, str]] = []
        findings_text = (report_texts.findings or "").strip()
        conclusion_text = (report_texts.conclusion or "").strip()
        if findings_text:
            sections.append((DiagnosticReportFieldTag.FINDINGS, findings_text))
        if conclusion_text:
            sections.append((DiagnosticReportFieldTag.CONCLUSION, conclusion_text))

        if not sections:
            result.status = STATUS_OK
            result.message = "No report text sections to index"
            result.value = []
            return result

        documents: list[SearchDocument] = []
        tx_items: list[dict[str, Any]] = []
        try:
            for field_tag, source_text in sections:
                doc = SearchDocument(
                    target_node_id=target_node_id,
                    text=source_text,
                    targetFieldTag=str(field_tag),
                    test_id=effective_test_id,
                    ActedBy=effective_acted_by,
                )
                rel = HasTextRelation(
                    start_node_id=target_node_id,
                    end_node_id=doc.id,
                    aspect=str(field_tag),
                    test_id=effective_test_id,
                    ActedBy=effective_acted_by,
                )
                doc_props = doc.to_neo4j_properties()
                rel_props = rel.model_dump()
                if rel.ExpiresAt is not None:
                    rel_props["ExpiresAt"] = rel.ExpiresAt.isoformat()
                documents.append(doc)
                tx_items.append({"doc": doc_props, "rel": rel_props})
        except (ValidationError, ValueError) as exc:
            logger.error(
                "diagnostic_report_text_model_validation_failed",
                diagnostic_report_id=clean_report_id,
                target_node_id=target_node_id,
                error=str(exc),
            )
            result.status = STATUS_BAD_DATA
            result.message = f"Invalid search document data for registration: {exc}"
            return result

        def _tx(tx: Any) -> list[dict[str, Any]]:
            res = tx.run(
                _UPSERT_REPORT_TEXTS_CYPHER,
                target_id=target_node_id,
                items=tx_items,
                acted_by=effective_acted_by,
            )
            return [record.data() for record in res]

        try:
            records = self.client.execute_write_tx_sync(_tx)
        except Exception as exc:
            logger.error(
                "diagnostic_report_text_register_failed",
                diagnostic_report_id=clean_report_id,
                target_node_id=target_node_id,
                error=str(exc),
                exc_info=True,
            )
            result.status = STATUS_INTERNAL_ERROR
            result.message = f"Failed to register search documents in Neo4j: {exc}"
            return result

        if not records:
            logger.warning(
                "diagnostic_report_target_node_not_found",
                diagnostic_report_id=clean_report_id,
                target_node_id=target_node_id,
                test_id=effective_test_id,
            )
            result.status = STATUS_BAD_DATA
            result.message = (
                f"Active DiagnosticReport node not found in Neo4j for report_id '{clean_report_id}' "
                f"(node_id='{target_node_id}')"
            )
            return result

        logger.info(
            "diagnostic_report_texts_indexed",
            diagnostic_report_id=clean_report_id,
            target_node_id=target_node_id,
            registered_count=len(records),
            document_ids=[rec.get("document_id") for rec in records],
        )
        result.status = STATUS_OK
        result.message = "Search documents stored in the DB"
        result.value = documents
        return result
