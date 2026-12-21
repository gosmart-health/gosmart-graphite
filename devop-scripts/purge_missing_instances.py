"""Find and optionally purge Neo4j Instance nodes whose local file:// SOP files do not exist.

Defaults to dry-run mode. Pass --delete to actually remove the matched nodes.

Usage:
    uv run python scripts/purge_missing_instances.py
    uv run python scripts/purge_missing_instances.py --delete --prune-empty
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

from gosmart_graphite.core.logging import get_logger, setup_logging
from gosmart_graphite.service.graph_service import graph_service

logger = get_logger("gosmart_gs.purge_missing_instances")

FIND_FILE_INSTANCES_QUERY = """
MATCH (i:Instance)
WHERE (i.Action IS NULL OR i.Action <> 'DELETE')
  AND i.storage_uri STARTS WITH 'file://'
  AND ($test_id IS NULL OR i.test_id = $test_id)
RETURN i.id AS id,
       i.sop_instance_uid AS sop_instance_uid,
       i.test_id AS test_id,
       i.storage_uri AS storage_uri
ORDER BY i.storage_uri
"""

DELETE_INSTANCES_QUERY = """
MATCH (i:Instance)
WHERE i.id IN $ids
DETACH DELETE i
RETURN count(i) AS deleted_count
"""

PRUNE_EMPTY_SERIES_QUERY = """
MATCH (se:Series)
WHERE NOT (se)-[:HAS_INSTANCE]->(:Instance)
DETACH DELETE se
RETURN count(se) AS deleted_count
"""

PRUNE_EMPTY_STUDIES_QUERY = """
MATCH (s:Study)
WHERE NOT (s)-[:HAS_SERIES]->(:Series)
DETACH DELETE s
RETURN count(s) AS deleted_count
"""

PRUNE_EMPTY_PATIENTS_QUERY = """
MATCH (p:Patient)
WHERE NOT (p)-[:HAS_STUDY]->(:Study)
  AND NOT (p)-[:HAS_DOCUMENT]->()
DETACH DELETE p
RETURN count(p) AS deleted_count
"""


def _local_file_exists(storage_uri: str) -> bool:
    parsed = urlparse(storage_uri)
    if parsed.scheme != "file":
        return True
    file_path = Path(unquote(parsed.path))
    return file_path.exists()


def purge_missing_instances(
    *,
    delete: bool = False,
    prune_empty: bool = False,
    test_id: Optional[str] = None,
) -> int:
    driver = graph_service.client.get_sync_driver()
    database = graph_service.client.settings.DB_DATABASE

    with driver.session(database=database) as session:
        rows: List[Dict[str, Any]] = [
            record.data() for record in session.run(FIND_FILE_INSTANCES_QUERY, test_id=test_id)
        ]

        missing = [row for row in rows if not _local_file_exists(row["storage_uri"])]
        present = len(rows) - len(missing)

        print(f"Scanned {len(rows)} file:// Instance node(s): {present} exist, {len(missing)} missing.")
        for row in missing:
            print(
                f"  MISSING  id={row['id']} sop={row['sop_instance_uid']} "
                f"test_id={row.get('test_id')} uri={row['storage_uri']}"
            )

        if not missing:
            print("Nothing to purge.")
            return 0

        if not delete:
            print("\nDry-run only. Re-run with --delete (and optionally --prune-empty) to remove these nodes.")
            return 0

        ids = [row["id"] for row in missing]
        deleted_instances = session.run(DELETE_INSTANCES_QUERY, ids=ids).single()["deleted_count"]
        print(f"\nDeleted {deleted_instances} missing Instance node(s).")

        if prune_empty:
            deleted_series = session.run(PRUNE_EMPTY_SERIES_QUERY).single()["deleted_count"]
            deleted_studies = session.run(PRUNE_EMPTY_STUDIES_QUERY).single()["deleted_count"]
            deleted_patients = session.run(PRUNE_EMPTY_PATIENTS_QUERY).single()["deleted_count"]
            print(
                f"Pruned empty hierarchy nodes: {deleted_series} Series, "
                f"{deleted_studies} Study, {deleted_patients} Patient."
            )

    return 0


def main() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description="Find and purge Instance nodes with missing local file:// SOP files.")
    parser.add_argument(
        "--delete",
        action="store_true",
        help="Actually DELETE matched Instance nodes (default is dry-run).",
    )
    parser.add_argument(
        "--prune-empty",
        action="store_true",
        help="After deleting instances, also delete Series/Study/Patient nodes with no remaining children.",
    )
    parser.add_argument(
        "--test-id",
        type=str,
        default=None,
        help="Restrict scan/purge to nodes matching this test_id.",
    )
    args = parser.parse_args()
    return purge_missing_instances(delete=args.delete, prune_empty=args.prune_empty, test_id=args.test_id)


if __name__ == "__main__":
    sys.exit(main())
