"""Backfill model-agnostic :SearchDocument nodes and [:HAS_TEXT] links for existing DiagnosticReports.

Reads active ``:DiagnosticReport`` nodes from Neo4j, parses their stored FHIR R4B ``resource``
JSON via :class:`DiagnosticReportService`, and idempotently registers extracted ``FINDINGS``
and ``CONCLUSION`` text sections so Neo4j's Lucene full-text index (``report_text_fulltext_idx``)
indexes them immediately.

Usage:
    uv run python scripts/backfill_search_documents.py --dry-run
    uv run python scripts/backfill_search_documents.py
    uv run python scripts/backfill_search_documents.py --test-id my_test_run
"""

from __future__ import annotations

import argparse
import json
from typing import Optional

from fhir.resources.R4B.diagnosticreport import DiagnosticReport

from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.db.neo4j import neo4j_client
from gosmart_graphite.model.result import STATUS_OK
from gosmart_graphite.service.diagnostic_report_service import DiagnosticReportService

logger = get_logger("gosmart_gs.backfill_search_documents")


def backfill_search_documents(
    *,
    dry_run: bool = False,
    test_id: Optional[str] = None,
    limit: Optional[int] = None,
    acted_by: str = "script:backfill_search_documents",
) -> dict[str, int]:
    """Parse and register :SearchDocument nodes for existing :DiagnosticReport nodes."""
    clean_test_id = test_id.strip() if isinstance(test_id, str) and test_id.strip() else None
    test_clause = "dr.test_id = $test_id" if clean_test_id is not None else "dr.test_id IS NULL"
    limit_clause = "LIMIT $limit" if limit is not None else ""
    cypher = f"""
    MATCH (dr:DiagnosticReport)
    WHERE {test_clause}
      AND (dr.Action IS NULL OR dr.Action <> 'DELETE')
      AND dr.resource IS NOT NULL
      AND dr.resource <> ''
    RETURN dr.id AS node_id, dr.resource_id AS resource_id, dr.resource AS resource
    ORDER BY dr.id ASC
    {limit_clause}
    """

    params: dict[str, object] = {}
    if clean_test_id is not None:
        params["test_id"] = clean_test_id
    if limit is not None:
        params["limit"] = limit

    driver = neo4j_client.get_sync_driver()
    with driver.session(database=neo4j_client.settings.DB_DATABASE) as session:
        rows = [rec.data() for rec in session.run(cypher, params)]

    dr_svc = DiagnosticReportService()
    stats = {
        "scanned": len(rows),
        "with_text": 0,
        "empty_text": 0,
        "registered_docs": 0,
        "parse_errors": 0,
        "register_errors": 0,
    }

    for row in rows:
        raw_resource = row.get("resource")
        resource_id = row.get("resource_id")
        try:
            payload = json.loads(raw_resource) if isinstance(raw_resource, str) else raw_resource
            if isinstance(payload, dict) and not payload.get("id") and resource_id:
                payload["id"] = str(resource_id)
            report = DiagnosticReport.model_validate(payload)
        except Exception as exc:
            stats["parse_errors"] += 1
            logger.warning(
                "backfill_diagnostic_report_parse_failed",
                node_id=row.get("node_id"),
                resource_id=resource_id,
                error=str(exc),
            )
            continue

        rt = dr_svc.parse_diagnostic_report(report)
        has_sections = bool((rt.findings or "").strip() or (rt.conclusion or "").strip())
        if not has_sections:
            stats["empty_text"] += 1
            continue

        stats["with_text"] += 1
        if dry_run:
            if (rt.findings or "").strip():
                stats["registered_docs"] += 1
            if (rt.conclusion or "").strip():
                stats["registered_docs"] += 1
            continue

        res = dr_svc.register_report_texts(rt, test_id=clean_test_id, acted_by=acted_by)
        if res.status == STATUS_OK:
            stats["registered_docs"] += len(res.value or [])
        else:
            stats["register_errors"] += 1
            logger.warning(
                "backfill_diagnostic_report_register_failed",
                node_id=row.get("node_id"),
                resource_id=resource_id,
                status=res.status,
                message=res.message,
            )

    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill :SearchDocument nodes from existing DiagnosticReports.")
    parser.add_argument("--dry-run", action="store_true", help="Parse and count without writing to Neo4j.")
    parser.add_argument("--test-id", default=None, help="Only backfill nodes matching this test_id (default: NULL).")
    parser.add_argument("--limit", type=int, default=None, help="Optional max number of DiagnosticReports to process.")
    args = parser.parse_args()

    stats = backfill_search_documents(dry_run=args.dry_run, test_id=args.test_id, limit=args.limit)
    mode = "DRY-RUN" if args.dry_run else "APPLIED"
    print(f"[{mode}] Backfill complete: {json.dumps(stats, indent=2)}")


if __name__ == "__main__":
    main()
