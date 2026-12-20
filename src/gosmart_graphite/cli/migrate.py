"""CLI commands for bidirectional (local <-> cloud) storage migration."""

from __future__ import annotations

import json
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from gosmart_graphite.actor.storage_migration_actor import (
    get_storage_migration_actor,
    stop_storage_migration_actor,
)
from gosmart_graphite.core.logging import setup_logging
from gosmart_graphite.db.neo4j import neo4j_client
from gosmart_graphite.model.storage_migration import VerifyMode
from gosmart_graphite.service.storage_migration_service import storage_migration_service

migrate_app = typer.Typer(
    name="migrate",
    help="Migrate media assets between local storage and cloud storage (GCS, S3, Azure).",
    add_completion=False,
)
console = Console()


def _parse_verify_mode(value: str) -> VerifyMode:
    norm = (value or "zero_egress").strip().lower()
    if norm == VerifyMode.ZERO_EGRESS.value:
        return VerifyMode.ZERO_EGRESS
    if norm == VerifyMode.SHA256_READBACK.value:
        return VerifyMode.SHA256_READBACK
    raise typer.BadParameter("verify-mode must be 'zero_egress' or 'sha256_readback'")


@migrate_app.command("plan")
def plan(
    src: str = typer.Option(..., "--src", help="Source storage root URI"),
    dst: str = typer.Option(..., "--dst", help="Destination storage root URI"),
    group_id: Optional[str] = typer.Option(None, "--group-id", help="Filter by Group ID"),
    study_uid: Optional[str] = typer.Option(None, "--study-uid", help="Filter by Study Instance UID"),
    test_id: Optional[str] = typer.Option(None, "--test-id", help="Filter by test_id"),
    include_tests: bool = typer.Option(False, "--include-tests", help="Include ephemeral test instances"),
):
    """Dry-run plan showing candidate counts, bytes, missing sources, and collisions."""
    setup_logging()
    try:
        resp = storage_migration_service.plan_migration_sync(
            src,
            dst,
            group_id=group_id,
            study_instance_uid=study_uid,
            test_id=test_id,
            include_tests=include_tests,
        )
        console.print(Panel(json.dumps(resp.model_dump(), indent=2, default=str), title="Storage Migration Plan"))
    except Exception as exc:
        console.print(f"[red]Error planning migration:[/red] {exc}")
        raise typer.Exit(code=1)
    finally:
        neo4j_client.close_sync() if hasattr(neo4j_client, "close_sync") else None


@migrate_app.command("start")
def start(
    src: str = typer.Option(..., "--src", help="Source storage root URI"),
    dst: str = typer.Option(..., "--dst", help="Destination storage root URI"),
    workers: Optional[int] = typer.Option(None, "--workers", "-w", help="Worker thread count"),
    verify_mode: str = typer.Option(
        "zero_egress",
        "--verify-mode",
        help="Verification mode: zero_egress (default) or sha256_readback",
    ),
    keep_representations: bool = typer.Option(
        False,
        "--keep-representations",
        help="Keep cached :HAS_REPRESENTATION edges instead of invalidating them",
    ),
    delete_source: bool = typer.Option(
        False,
        "--delete-source",
        help="Delete source files after verified copy and graph commit (default: False)",
    ),
    group_id: Optional[str] = typer.Option(None, "--group-id", help="Filter by Group ID"),
    study_uid: Optional[str] = typer.Option(None, "--study-uid", help="Filter by Study Instance UID"),
    test_id: Optional[str] = typer.Option(None, "--test-id", help="Optional test_id scope"),
    include_tests: bool = typer.Option(False, "--include-tests", help="Include ephemeral test instances"),
):
    """Execute a storage migration job and wait for completion."""
    setup_logging()
    mode = _parse_verify_mode(verify_mode)
    try:
        canon_src, canon_dst, _ = storage_migration_service.validate_migration_pair(src, dst)
        storage_migration_service.preflight_check_destination_sync(canon_dst)
        job = storage_migration_service.create_job_sync(
            canon_src,
            canon_dst,
            verify_mode=mode,
            delete_source=delete_source,
            invalidate_representations=not keep_representations,
            group_id=group_id,
            study_instance_uid=study_uid,
            acted_by="user:cli",
            test_id=test_id,
        )
        console.print(f"[cyan]Created migration job:[/cyan] {job.id} ({canon_src} -> {canon_dst})")

        actor = get_storage_migration_actor()
        try:
            res = actor.ask(
                {
                    "type": "START_JOB",
                    "job_id": job.id,
                    "max_workers": workers,
                    "acted_by": "user:cli",
                    "include_tests": include_tests,
                    "test_id": test_id,
                    "blocking": True,
                },
                timeout=3600.0,
            )
        finally:
            stop_storage_migration_actor()

        final_job = res.get("job") or {}
        console.print(Panel(json.dumps(final_job, indent=2, default=str), title=f"Migration Job {job.id}"))
        if final_job.get("failed_count", 0) > 0:
            raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as exc:
        console.print(f"[red]Migration failed:[/red] {exc}")
        raise typer.Exit(code=1)


@migrate_app.command("status")
def status(job_id: str = typer.Argument(..., help="Storage migration job ID")):
    """Show status and counters for a storage migration job."""
    setup_logging()
    job = storage_migration_service.get_job_sync(job_id)
    if not job:
        console.print(f"[red]Job not found:[/red] {job_id}")
        raise typer.Exit(code=1)
    console.print(Panel(json.dumps(job, indent=2, default=str), title=f"Migration Job {job_id}"))


@migrate_app.command("list")
def list_jobs(
    limit: int = typer.Option(20, "--limit", "-l", help="Maximum jobs to list"),
    include_tests: bool = typer.Option(False, "--include-tests", help="Include test migration jobs"),
):
    """List recent storage migration jobs."""
    setup_logging()
    jobs = storage_migration_service.list_jobs_sync(limit=limit, include_tests=include_tests)
    if not jobs:
        console.print("[yellow]No storage migration jobs found.[/yellow]")
        return

    table = Table(title="Storage Migration Jobs")
    table.add_column("Job ID", style="cyan")
    table.add_column("Direction")
    table.add_column("Status", style="bold")
    table.add_column("Completed", justify="right")
    table.add_column("Skipped", justify="right")
    table.add_column("Failed", justify="right")
    table.add_column("Bytes", justify="right")
    for j in jobs:
        table.add_row(
            j["id"],
            j["direction"],
            j["status"],
            str(j["completed_count"]),
            str(j["skipped_count"]),
            str(j["failed_count"]),
            str(j["bytes_transferred"]),
        )
    console.print(table)


@migrate_app.command("failures")
def failures(
    job_id: str = typer.Argument(..., help="Storage migration job ID"),
    include_resolved: bool = typer.Option(False, "--include-resolved", help="Include resolved failures"),
):
    """List failed items recorded for a migration job."""
    setup_logging()
    rows = storage_migration_service.list_failures_sync(job_id, include_resolved=include_resolved)
    console.print(Panel(json.dumps(rows, indent=2, default=str), title=f"Failures ({len(rows)}) for {job_id}"))


@migrate_app.command("resume")
def resume(
    job_id: str = typer.Argument(..., help="Storage migration job ID to resume"),
    workers: Optional[int] = typer.Option(None, "--workers", "-w", help="Worker thread count"),
    include_tests: bool = typer.Option(False, "--include-tests", help="Include test instances"),
):
    """Resume a paused or interrupted migration job from its last cursor."""
    setup_logging()
    actor = get_storage_migration_actor()
    try:
        res = actor.ask(
            {
                "type": "RESUME_JOB",
                "job_id": job_id,
                "max_workers": workers,
                "acted_by": "user:cli",
                "include_tests": include_tests,
                "blocking": True,
            },
            timeout=3600.0,
        )
    finally:
        stop_storage_migration_actor()
    console.print(Panel(json.dumps(res, indent=2, default=str), title=f"Resume Result {job_id}"))


@migrate_app.command("pause")
def pause(job_id: str = typer.Argument(..., help="Storage migration job ID to pause")):
    """Request a pause on a running migration job."""
    setup_logging()
    job = storage_migration_service.update_job_sync(job_id, acted_by="user:cli", status="PAUSING")
    if not job:
        console.print(f"[red]Job not found:[/red] {job_id}")
        raise typer.Exit(code=1)
    console.print(f"[yellow]Pause requested for job {job_id}[/yellow]")


@migrate_app.command("cancel")
def cancel(job_id: str = typer.Argument(..., help="Storage migration job ID to cancel")):
    """Cancel a migration job."""
    setup_logging()
    job = storage_migration_service.update_job_sync(job_id, acted_by="user:cli", status="CANCELLED")
    if not job:
        console.print(f"[red]Job not found:[/red] {job_id}")
        raise typer.Exit(code=1)
    console.print(f"[yellow]Cancelled job {job_id}[/yellow]")


@migrate_app.command("retry-failed")
def retry_failed(
    job_id: str = typer.Argument(..., help="Storage migration job ID"),
    workers: Optional[int] = typer.Option(None, "--workers", "-w", help="Worker thread count"),
):
    """Retry unresolved failures recorded for a migration job."""
    setup_logging()
    actor = get_storage_migration_actor()
    try:
        res = actor.ask(
            {
                "type": "RETRY_FAILED",
                "job_id": job_id,
                "max_workers": workers,
                "acted_by": "user:cli",
                "blocking": True,
            },
            timeout=3600.0,
        )
    finally:
        stop_storage_migration_actor()
    console.print(Panel(json.dumps(res, indent=2, default=str), title=f"Retry Result {job_id}"))


@migrate_app.command("reconcile")
def reconcile(
    src: str = typer.Option(..., "--src", help="Source storage root URI"),
    dst: str = typer.Option(..., "--dst", help="Destination storage root URI"),
    include_tests: bool = typer.Option(False, "--include-tests", help="Include test instances"),
    test_id: Optional[str] = typer.Option(None, "--test-id", help="Filter by test_id"),
):
    """Reconcile Neo4j :Instance records against source and destination storage."""
    setup_logging()
    try:
        resp = storage_migration_service.reconcile_sync(src, dst, include_tests=include_tests, test_id=test_id)
        console.print(Panel(json.dumps(resp.model_dump(), indent=2, default=str), title="Storage Reconciliation"))
    except Exception as exc:
        console.print(f"[red]Reconciliation failed:[/red] {exc}")
        raise typer.Exit(code=1)


@migrate_app.command("purge-source")
def purge_source(
    job_id: str = typer.Argument(..., help="Completed migration job ID"),
    confirm: bool = typer.Option(False, "--confirm", help="Confirm deletion of source objects"),
):
    """Delete source objects for instances confirmed migrated to destination."""
    setup_logging()
    if not confirm:
        console.print("[red]Aborted: pass --confirm to delete source objects.[/red]")
        raise typer.Exit(code=1)
    try:
        res = storage_migration_service.purge_source_for_job_sync(job_id, acted_by="user:cli")
        console.print(Panel(json.dumps(res, indent=2, default=str), title=f"Purge Source Result {job_id}"))
    except Exception as exc:
        console.print(f"[red]Purge failed:[/red] {exc}")
        raise typer.Exit(code=1)


@migrate_app.command("rollback")
def rollback(
    job_id: str = typer.Argument(..., help="Migration job ID to roll back"),
    confirm: bool = typer.Option(False, "--confirm", help="Confirm rollback of :Instance URIs"),
):
    """Restore :Instance and :HAS_INSTANCE storage URIs from previous_storage_uri where source exists."""
    setup_logging()
    if not confirm:
        console.print("[red]Aborted: pass --confirm to roll back instance URIs.[/red]")
        raise typer.Exit(code=1)
    try:
        res = storage_migration_service.rollback_job_sync(job_id, acted_by="user:cli")
        console.print(Panel(json.dumps(res, indent=2, default=str), title=f"Rollback Result {job_id}"))
    except Exception as exc:
        console.print(f"[red]Rollback failed:[/red] {exc}")
        raise typer.Exit(code=1)
