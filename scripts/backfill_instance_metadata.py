"""One-shot backfill for missing pixel/transfer-syntax metadata on Neo4j Instance nodes.

Usage:
    uv run python scripts/backfill_instance_metadata.py --dry-run
    uv run python scripts/backfill_instance_metadata.py
"""

from __future__ import annotations

import argparse
import io
import sys
from typing import Any, Dict, List, Optional

import pydicom

from gosmart_graphite.core.logging import get_logger, setup_logging
from gosmart_graphite.service.graph_service import graph_service
from gosmart_graphite.service.media_service import media_service
from gosmart_graphite.service.transcode_service import get_transfer_syntax_name

logger = get_logger("gosmart_gs.backfill_instance_metadata")

FIND_MISSING_QUERY = """
MATCH (i:Instance)
WHERE (i.Action IS NULL OR i.Action <> 'DELETE')
  AND i.storage_uri IS NOT NULL AND i.storage_uri <> ''
  AND ($test_id IS NULL OR i.test_id = $test_id)
  AND (
    i.photometric_interpretation IS NULL
    OR i.samples_per_pixel IS NULL
    OR i.bits_allocated IS NULL
    OR i.number_of_frames IS NULL
    OR i.transfer_syntax_uid IS NULL
  )
RETURN i.id AS id,
       i.sop_instance_uid AS sop_instance_uid,
       i.storage_uri AS storage_uri,
       i.transfer_syntax_uid AS transfer_syntax_uid,
       i.photometric_interpretation AS photometric_interpretation,
       i.samples_per_pixel AS samples_per_pixel,
       i.bits_allocated AS bits_allocated,
       i.number_of_frames AS number_of_frames,
       i.rows AS rows,
       i.columns AS columns
LIMIT $limit
"""

UPDATE_METADATA_QUERY = """
MATCH (i:Instance {id: $id})
WHERE (i.Action IS NULL OR i.Action <> 'DELETE')
SET i.transfer_syntax_uid = coalesce(i.transfer_syntax_uid, $transfer_syntax_uid),
    i.transfer_syntax_name = coalesce(i.transfer_syntax_name, $transfer_syntax_name),
    i.photometric_interpretation = coalesce(i.photometric_interpretation, $photometric_interpretation),
    i.samples_per_pixel = coalesce(i.samples_per_pixel, $samples_per_pixel),
    i.bits_allocated = coalesce(i.bits_allocated, $bits_allocated),
    i.number_of_frames = coalesce(i.number_of_frames, $number_of_frames),
    i.rows = coalesce(i.rows, $rows),
    i.columns = coalesce(i.columns, $columns),
    i.UpdatedAt = datetime({timezone: 'UTC'})
RETURN i.id AS id
"""


def _extract_metadata(raw_bytes: bytes) -> Dict[str, Any]:
    hdr = pydicom.dcmread(io.BytesIO(raw_bytes), stop_before_pixels=True, force=True)
    fm_ts = getattr(getattr(hdr, "file_meta", None), "TransferSyntaxUID", None)
    ts_uid = str(fm_ts) if fm_ts else None
    ts_name = get_transfer_syntax_name(ts_uid) if ts_uid else None
    pi_raw = getattr(hdr, "PhotometricInterpretation", None)
    pi = str(pi_raw).strip() if pi_raw else None
    samples = int(hdr.SamplesPerPixel) if hasattr(hdr, "SamplesPerPixel") and hdr.SamplesPerPixel is not None else None
    bits = int(hdr.BitsAllocated) if hasattr(hdr, "BitsAllocated") and hdr.BitsAllocated is not None else None
    frames_raw = getattr(hdr, "NumberOfFrames", None)
    if frames_raw is not None:
        number_of_frames: Optional[int] = int(frames_raw)
    elif pi is not None or samples is not None:
        number_of_frames = 1
    else:
        number_of_frames = None
    rows = int(hdr.Rows) if hasattr(hdr, "Rows") and hdr.Rows is not None else None
    columns = int(hdr.Columns) if hasattr(hdr, "Columns") and hdr.Columns is not None else None
    return {
        "transfer_syntax_uid": ts_uid,
        "transfer_syntax_name": ts_name,
        "photometric_interpretation": pi,
        "samples_per_pixel": samples,
        "bits_allocated": bits,
        "number_of_frames": number_of_frames,
        "rows": rows,
        "columns": columns,
    }


def backfill(limit: int = 500, dry_run: bool = False, test_id: Optional[str] = None) -> int:
    driver = graph_service.client.get_sync_driver()
    database = graph_service.client.settings.DB_DATABASE
    counts = {"scanned": 0, "updated": 0, "skipped": 0, "failed": 0}

    with driver.session(database=database) as session:
        rows: List[Dict[str, Any]] = [
            record.data() for record in session.run(FIND_MISSING_QUERY, limit=limit, test_id=test_id)
        ]

        for row in rows:
            counts["scanned"] += 1
            storage_uri = row["storage_uri"]
            sop_uid = row.get("sop_instance_uid")
            try:
                raw_bytes = media_service.read_sync(storage_uri)
                meta = _extract_metadata(raw_bytes)
                if all(meta[k] is None for k in meta):
                    counts["skipped"] += 1
                    continue
                if dry_run:
                    logger.info(
                        "backfill_dry_run",
                        sop_instance_uid=sop_uid,
                        storage_uri=storage_uri,
                        metadata=meta,
                    )
                    counts["updated"] += 1
                    continue
                session.run(UPDATE_METADATA_QUERY, id=row["id"], **meta).consume()
                counts["updated"] += 1
                logger.info("backfill_instance_updated", sop_instance_uid=sop_uid, metadata=meta)
            except Exception as exc:
                counts["failed"] += 1
                logger.warning(
                    "backfill_instance_failed",
                    sop_instance_uid=sop_uid,
                    storage_uri=storage_uri,
                    error=str(exc),
                )

    logger.info("backfill_completed", dry_run=dry_run, **counts)
    print(f"Backfill summary (dry_run={dry_run}): {counts}")
    return 1 if counts["failed"] > 0 else 0


def main() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description="Backfill missing Instance pixel/TS metadata in Neo4j.")
    parser.add_argument("--limit", type=int, default=500, help="Maximum number of Instance nodes to inspect.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and log updates without writing to Neo4j.")
    parser.add_argument("--test-id", type=str, default=None, help="Restrict backfill to nodes with this test_id.")
    args = parser.parse_args()
    return backfill(limit=args.limit, dry_run=args.dry_run, test_id=args.test_id)


if __name__ == "__main__":
    sys.exit(main())
