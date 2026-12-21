"""Pykka actor pool orchestrating background bidirectional (local <-> cloud) storage migrations."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, Optional

import pykka

from gosmart_graphite.actor.audit_actor import record_audit
from gosmart_graphite.core.config import get_settings
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.model.storage_migration import MigrationStatus
from gosmart_graphite.service.storage_migration_service import (
    StorageMigrationService,
    storage_migration_service,
)

logger = get_logger("gosmart_gs.storage_migration_actor")


class _TokenBucketLimiter:
    """Thread-safe token bucket rate limiter in bytes per second."""

    def __init__(self, mbps: float) -> None:
        self.bytes_per_sec = max(0.0, (mbps * 1_000_000.0) / 8.0)
        self._lock = threading.Lock()
        self._tokens = self.bytes_per_sec
        self._last_ts = time.monotonic()

    def consume(self, num_bytes: int) -> None:
        if self.bytes_per_sec <= 0 or num_bytes <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._last_ts)
                self._last_ts = now
                self._tokens = min(self.bytes_per_sec, self._tokens + elapsed * self.bytes_per_sec)
                if self._tokens >= num_bytes:
                    self._tokens -= num_bytes
                    return
                wait_sec = (num_bytes - self._tokens) / self.bytes_per_sec
            time.sleep(min(wait_sec, 0.5))


class StorageMigrationActor(pykka.ThreadingActor):
    """Coordinator actor executing resumable storage migration jobs with bounded worker threads."""

    use_daemon_thread = True

    def __init__(self, service: Optional[StorageMigrationService] = None) -> None:
        super().__init__()
        self.service = service or storage_migration_service
        self.settings = get_settings()
        self._pause_flags: Dict[str, threading.Event] = {}
        self._cancel_flags: Dict[str, threading.Event] = {}
        self._active_threads: Dict[str, threading.Thread] = {}
        self._shutdown_event = threading.Event()

    def on_start(self) -> None:
        logger.info("storage_migration_actor_started", actor_urn=self.actor_ref.actor_urn)

    def on_stop(self) -> None:
        self._shutdown_event.set()
        for ev in self._pause_flags.values():
            ev.set()
        logger.info("storage_migration_actor_stopped", actor_urn=self.actor_ref.actor_urn)

    def on_receive(self, message: Dict[str, Any]) -> Any:
        if not isinstance(message, dict):
            return {"success": False, "error": f"Unsupported message type: {type(message).__name__}"}
        msg_type = str(message.get("type", "")).upper()

        if msg_type == "PING":
            return {"status": "PONG", "active_jobs": list(self._active_threads.keys())}
        if msg_type == "START_JOB":
            return self._dispatch_job(
                job_id=str(message["job_id"]),
                max_workers=message.get("max_workers"),
                acted_by=str(message.get("acted_by") or "system"),
                include_tests=bool(message.get("include_tests", False)),
                test_id=message.get("test_id"),
                blocking=bool(message.get("blocking", False)),
                resume=False,
            )
        if msg_type == "RESUME_JOB":
            return self._dispatch_job(
                job_id=str(message["job_id"]),
                max_workers=message.get("max_workers"),
                acted_by=str(message.get("acted_by") or "system"),
                include_tests=bool(message.get("include_tests", False)),
                test_id=message.get("test_id"),
                blocking=bool(message.get("blocking", False)),
                resume=True,
            )
        if msg_type == "PAUSE_JOB":
            return self._pause_job(str(message["job_id"]), acted_by=str(message.get("acted_by") or "system"))
        if msg_type == "CANCEL_JOB":
            return self._cancel_job(str(message["job_id"]), acted_by=str(message.get("acted_by") or "system"))
        if msg_type == "RETRY_FAILED":
            return self._retry_failed(
                job_id=str(message["job_id"]),
                max_workers=message.get("max_workers"),
                acted_by=str(message.get("acted_by") or "system"),
                blocking=bool(message.get("blocking", False)),
            )
        if msg_type == "STATUS":
            job = self.service.get_job_sync(str(message["job_id"]))
            return {"success": bool(job), "job": job}
        return {"success": False, "error": f"Unknown message type: {msg_type}"}

    def _pause_job(self, job_id: str, acted_by: str) -> Dict[str, Any]:
        ev = self._pause_flags.setdefault(job_id, threading.Event())
        ev.set()
        job = self.service.update_job_sync(job_id, acted_by=acted_by, status=MigrationStatus.PAUSING)
        if not job:
            return {"success": False, "error": f"Job not found: {job_id}"}
        record_audit(
            action=AuditAction.STORAGE_MIGRATION_PAUSED,
            actor_id=f"user:{acted_by}",
            actor=acted_by,
            target_id=f"storage_migration_job:{job_id}",
            target=f"Migration Job {job_id}",
            status_code=200,
            status_message="Storage migration pause requested",
            severity="INFO",
            result="Pause requested",
            details={"job_id": job_id},
            test_id=job.get("test_id"),
        )
        return {"success": True, "job": job}

    def _cancel_job(self, job_id: str, acted_by: str) -> Dict[str, Any]:
        ev = self._cancel_flags.setdefault(job_id, threading.Event())
        ev.set()
        job = self.service.update_job_sync(job_id, acted_by=acted_by, status=MigrationStatus.CANCELLED)
        if not job:
            return {"success": False, "error": f"Job not found: {job_id}"}
        record_audit(
            action=AuditAction.STORAGE_MIGRATION_CANCELLED,
            actor_id=f"user:{acted_by}",
            actor=acted_by,
            target_id=f"storage_migration_job:{job_id}",
            target=f"Migration Job {job_id}",
            status_code=200,
            status_message="Storage migration cancelled",
            severity="INFO",
            result="Cancelled",
            details={"job_id": job_id},
            test_id=job.get("test_id"),
        )
        return {"success": True, "job": job}

    def _dispatch_job(
        self,
        *,
        job_id: str,
        max_workers: Optional[int],
        acted_by: str,
        include_tests: bool,
        test_id: Optional[str],
        blocking: bool,
        resume: bool,
    ) -> Dict[str, Any]:
        job = self.service.get_job_sync(job_id)
        if not job:
            return {"success": False, "error": f"Migration job not found: {job_id}"}

        existing = self._active_threads.get(job_id)
        if existing and existing.is_alive():
            return {"success": True, "job": job, "message": "Job is already running"}

        self._pause_flags[job_id] = threading.Event()
        self._cancel_flags[job_id] = threading.Event()

        if blocking:
            final_job = self._run_job(
                job_id=job_id,
                max_workers=max_workers,
                acted_by=acted_by,
                include_tests=include_tests,
                test_id=test_id or job.get("test_id"),
                resume=resume,
            )
            return {"success": True, "job": final_job}

        t = threading.Thread(
            target=self._run_job,
            kwargs={
                "job_id": job_id,
                "max_workers": max_workers,
                "acted_by": acted_by,
                "include_tests": include_tests,
                "test_id": test_id or job.get("test_id"),
                "resume": resume,
            },
            daemon=True,
            name=f"storage-migration-{job_id[:8]}",
        )
        self._active_threads[job_id] = t
        t.start()
        return {"success": True, "job": self.service.get_job_sync(job_id)}

    def _run_job(
        self,
        *,
        job_id: str,
        max_workers: Optional[int],
        acted_by: str,
        include_tests: bool,
        test_id: Optional[str],
        resume: bool,
    ) -> Optional[Dict[str, Any]]:
        job = self.service.get_job_sync(job_id)
        if not job:
            return None

        pause_ev = self._pause_flags.setdefault(job_id, threading.Event())
        cancel_ev = self._cancel_flags.setdefault(job_id, threading.Event())
        workers = int(max_workers or getattr(self.settings, "STORAGE_MIGRATION_MAX_WORKERS", 4))
        batch_size = int(getattr(self.settings, "STORAGE_MIGRATION_BATCH_SIZE", 100))
        mbps = float(getattr(self.settings, "STORAGE_MIGRATION_MAX_BANDWIDTH_MBPS", 0.0))
        limiter = _TokenBucketLimiter(mbps).consume if mbps > 0 else None

        src_root = job["source_root_uri"]
        dst_root = job["dest_root_uri"]
        verify_mode = job.get("verify_mode", "zero_egress")
        delete_source = bool(job.get("delete_source", False))
        invalidate_reps = bool(job.get("invalidate_representations", True))

        completed = int(job.get("completed_count", 0))
        skipped = int(job.get("skipped_count", 0))
        failed = int(job.get("failed_count", 0))
        deleted = int(job.get("source_deleted_count", 0))
        reps_invalidated = int(job.get("representations_invalidated_count", 0))
        bytes_transferred = int(job.get("bytes_transferred", 0))
        total_count = int(job.get("total_count", 0))
        cursor = job.get("last_cursor_instance_id") if resume else None

        self.service.update_job_sync(job_id, acted_by=acted_by, status=MigrationStatus.RUNNING)
        record_audit(
            action=AuditAction.STORAGE_MIGRATION_RESUMED if resume else AuditAction.STORAGE_MIGRATION_STARTED,
            actor_id=f"user:{acted_by}",
            actor=acted_by,
            target_id=f"storage_migration_job:{job_id}",
            target=f"Migration Job {job_id}",
            status_code=200,
            status_message=f"Storage migration {src_root} -> {dst_root}",
            severity="INFO",
            result="Running",
            details={
                "job_id": job_id,
                "source_root_uri": src_root,
                "dest_root_uri": dst_root,
                "direction": job.get("direction"),
                "verify_mode": verify_mode,
                "delete_source": delete_source,
            },
            test_id=test_id,
        )

        final_status = MigrationStatus.COMPLETED
        error_summary: Optional[str] = None

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                while True:
                    if cancel_ev.is_set():
                        final_status = MigrationStatus.CANCELLED
                        break
                    if pause_ev.is_set() or self._shutdown_event.is_set():
                        final_status = MigrationStatus.PAUSED
                        break

                    batch = self.service.list_candidate_instances_sync(
                        src_root,
                        group_id=job.get("group_id"),
                        study_instance_uid=job.get("study_instance_uid"),
                        test_id=test_id,
                        include_tests=include_tests,
                        after_instance_id=cursor,
                        limit=batch_size,
                    )
                    if not batch:
                        break

                    total_count += len(batch)
                    futures = {
                        pool.submit(
                            self.service.migrate_single_instance_sync,
                            job_id=job_id,
                            instance=inst,
                            source_root_uri=src_root,
                            dest_root_uri=dst_root,
                            verify_mode=verify_mode,
                            delete_source=delete_source,
                            invalidate_representations=invalidate_reps,
                            bandwidth_limiter=limiter,
                            acted_by=acted_by,
                            test_id=test_id,
                        ): inst
                        for inst in batch
                    }

                    for fut in as_completed(futures):
                        res = fut.result()
                        outcome = res.get("outcome")
                        bytes_transferred += int(res.get("bytes_copied") or 0)
                        reps_invalidated += int(res.get("representations_invalidated") or 0)
                        if res.get("source_deleted"):
                            deleted += 1
                        if outcome == "COMPLETED":
                            completed += 1
                        elif outcome in ("SKIPPED_ALREADY_MIGRATED", "SKIPPED_CONCURRENT"):
                            skipped += 1
                        else:
                            failed += 1

                    cursor = batch[-1]["id"]
                    self.service.update_job_sync(
                        job_id,
                        acted_by=acted_by,
                        last_cursor_instance_id=cursor,
                        total_count=total_count,
                        completed_count=completed,
                        skipped_count=skipped,
                        failed_count=failed,
                        source_deleted_count=deleted,
                        representations_invalidated_count=reps_invalidated,
                        bytes_transferred=bytes_transferred,
                    )

            if final_status == MigrationStatus.COMPLETED and failed > 0:
                final_status = MigrationStatus.COMPLETED_WITH_ERRORS
        except Exception as exc:
            final_status = MigrationStatus.FAILED
            error_summary = str(exc)
            logger.error("storage_migration_job_failed", job_id=job_id, error=str(exc), exc_info=True)
        finally:
            self._active_threads.pop(job_id, None)

        updated_job = self.service.update_job_sync(
            job_id,
            acted_by=acted_by,
            status=final_status,
            last_cursor_instance_id=cursor,
            total_count=total_count,
            completed_count=completed,
            skipped_count=skipped,
            failed_count=failed,
            source_deleted_count=deleted,
            representations_invalidated_count=reps_invalidated,
            bytes_transferred=bytes_transferred,
            error_summary=error_summary,
        )
        audit_action = (
            AuditAction.STORAGE_MIGRATION_FAILED
            if final_status == MigrationStatus.FAILED
            else AuditAction.STORAGE_MIGRATION_COMPLETED
        )
        record_audit(
            action=audit_action,
            actor_id=f"user:{acted_by}",
            actor=acted_by,
            target_id=f"storage_migration_job:{job_id}",
            target=f"Migration Job {job_id}",
            status_code=500 if final_status == MigrationStatus.FAILED else 200,
            status_message=f"Migration finished with status={final_status.value}",
            severity="ERROR" if final_status == MigrationStatus.FAILED else "INFO",
            result=final_status.value,
            details={
                "job_id": job_id,
                "status": final_status.value,
                "total_count": total_count,
                "completed_count": completed,
                "skipped_count": skipped,
                "failed_count": failed,
                "bytes_transferred": bytes_transferred,
            },
            test_id=test_id,
        )
        return updated_job

    def _retry_failed(
        self,
        *,
        job_id: str,
        max_workers: Optional[int],
        acted_by: str,
        blocking: bool,
    ) -> Dict[str, Any]:
        job = self.service.get_job_sync(job_id)
        if not job:
            return {"success": False, "error": f"Migration job not found: {job_id}"}

        def _do_retry() -> Dict[str, Any]:
            failures = self.service.list_failures_sync(job_id, include_resolved=False, limit=1000)
            if not failures:
                return {"success": True, "job": self.service.get_job_sync(job_id), "retried": 0, "resolved": 0}

            src_root = job["source_root_uri"]
            dst_root = job["dest_root_uri"]
            resolved_count = 0
            completed = int(job.get("completed_count", 0))
            failed = int(job.get("failed_count", 0))
            bytes_transferred = int(job.get("bytes_transferred", 0))

            for fail in failures:
                inst = {
                    "id": fail["instance_id"],
                    "sop_instance_uid": fail.get("sop_instance_uid"),
                    "storage_uri": fail["source_uri"],
                    "file_size_bytes": None,
                }
                res = self.service.migrate_single_instance_sync(
                    job_id=job_id,
                    instance=inst,
                    source_root_uri=src_root,
                    dest_root_uri=dst_root,
                    verify_mode=job.get("verify_mode", "zero_egress"),
                    delete_source=bool(job.get("delete_source", False)),
                    invalidate_representations=bool(job.get("invalidate_representations", True)),
                    acted_by=acted_by,
                    test_id=job.get("test_id"),
                )
                if res.get("outcome") in ("COMPLETED", "SKIPPED_ALREADY_MIGRATED"):
                    self.service.mark_failure_resolved_sync(fail["id"], acted_by=acted_by)
                    resolved_count += 1
                    completed += 1
                    failed = max(0, failed - 1)
                    bytes_transferred += int(res.get("bytes_copied") or 0)

            new_status = MigrationStatus.COMPLETED if failed == 0 else MigrationStatus.COMPLETED_WITH_ERRORS
            updated = self.service.update_job_sync(
                job_id,
                acted_by=acted_by,
                status=new_status,
                completed_count=completed,
                failed_count=failed,
                bytes_transferred=bytes_transferred,
            )
            return {"success": True, "job": updated, "retried": len(failures), "resolved": resolved_count}

        if blocking:
            return _do_retry()

        t = threading.Thread(target=_do_retry, daemon=True, name=f"storage-retry-{job_id[:8]}")
        t.start()
        return {"success": True, "job": job, "message": "Retry of failed items started"}


_storage_migration_actor_ref: Optional[pykka.ActorRef] = None


def get_storage_migration_actor() -> pykka.ActorRef:
    """Get or start the singleton StorageMigrationActor."""
    global _storage_migration_actor_ref
    if _storage_migration_actor_ref is None or not _storage_migration_actor_ref.is_alive():
        _storage_migration_actor_ref = StorageMigrationActor.start()
    return _storage_migration_actor_ref


def stop_storage_migration_actor() -> None:
    """Stop the StorageMigrationActor if running."""
    global _storage_migration_actor_ref
    if _storage_migration_actor_ref is not None and _storage_migration_actor_ref.is_alive():
        _storage_migration_actor_ref.stop()
        _storage_migration_actor_ref = None


__all__ = [
    "StorageMigrationActor",
    "get_storage_migration_actor",
    "stop_storage_migration_actor",
]
