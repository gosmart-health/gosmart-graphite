"""Core business logic and Neo4j persistence for bidirectional (local <-> cloud) storage migration."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from gosmart_graphite.actor.audit_actor import record_audit
from gosmart_graphite.core.config import Settings, get_settings
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.db.neo4j import Neo4jClient, neo4j_client
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.model.media import StorageScheme
from gosmart_graphite.model.storage_migration import (
    MigrationDirection,
    MigrationPlanResponse,
    MigrationReconcileResponse,
    MigrationStatus,
    StorageMigrationFailureNode,
    StorageMigrationJobNode,
    VerifyMode,
)
from gosmart_graphite.service.media_service import MediaService, media_service

logger = get_logger("gosmart_gs.storage_migration")

_LOCAL_SCHEMES = {StorageScheme.FILE, StorageScheme.UNC}
_CLOUD_SCHEMES = {StorageScheme.GCS, StorageScheme.S3, StorageScheme.AZ, StorageScheme.AZURE}
_UNSUPPORTED_URL_PREFIXES = ("http://", "https://", "ftp://", "ftps://")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_iso(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    if hasattr(val, "to_native"):
        return val.to_native().isoformat()
    return str(val)


def _node_props_to_job_dict(props: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize Neo4j StorageMigrationJob properties into API response keys."""
    return {
        "id": props.get("id", ""),
        "job_key": props.get("job_key", ""),
        "source_root_uri": props.get("source_root_uri", ""),
        "dest_root_uri": props.get("dest_root_uri", ""),
        "direction": props.get("direction", ""),
        "status": props.get("status", MigrationStatus.PENDING.value),
        "verify_mode": props.get("verify_mode", VerifyMode.ZERO_EGRESS.value),
        "delete_source": bool(props.get("delete_source", False)),
        "invalidate_representations": bool(props.get("invalidate_representations", True)),
        "dry_run": bool(props.get("dry_run", False)),
        "group_id": props.get("group_id"),
        "study_instance_uid": props.get("study_instance_uid"),
        "last_cursor_instance_id": props.get("last_cursor_instance_id"),
        "total_count": int(props.get("total_count", 0) or 0),
        "completed_count": int(props.get("completed_count", 0) or 0),
        "skipped_count": int(props.get("skipped_count", 0) or 0),
        "failed_count": int(props.get("failed_count", 0) or 0),
        "source_deleted_count": int(props.get("source_deleted_count", 0) or 0),
        "representations_invalidated_count": int(props.get("representations_invalidated_count", 0) or 0),
        "bytes_transferred": int(props.get("bytes_transferred", 0) or 0),
        "error_summary": props.get("error_summary"),
        "test_id": props.get("test_id"),
        "acted_by": props.get("ActedBy"),
        "created_at": _to_iso(props.get("CreatedAt")),
        "updated_at": _to_iso(props.get("UpdatedAt")),
    }


def _node_props_to_failure_dict(props: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize Neo4j StorageMigrationFailure properties into API response keys."""
    return {
        "id": props.get("id", ""),
        "job_id": props.get("job_id", ""),
        "instance_id": props.get("instance_id", ""),
        "sop_instance_uid": props.get("sop_instance_uid"),
        "source_uri": props.get("source_uri", ""),
        "dest_uri": props.get("dest_uri", ""),
        "attempts": int(props.get("attempts", 1) or 1),
        "error_type": props.get("error_type", "Exception"),
        "error_message": props.get("error_message", ""),
        "resolved": bool(props.get("resolved", False)),
        "test_id": props.get("test_id"),
        "created_at": _to_iso(props.get("CreatedAt")),
        "updated_at": _to_iso(props.get("UpdatedAt")),
    }


class StorageMigrationService:
    """Service managing validation, planning, graph commits, reconciliation, and rollback for storage migrations."""

    def __init__(
        self,
        client: Optional[Neo4jClient] = None,
        media: Optional[MediaService] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self.client = client or neo4j_client
        self.media = media or media_service
        self.settings = settings or get_settings()

    # -------------------------------------------------------------------------
    # URI Validation, Security Allowlist & Mapping
    # -------------------------------------------------------------------------

    def _get_allowed_local_roots_sync(self) -> List[Path]:
        """Resolve local filesystem root allowlist from settings and active DICOMConfiguration nodes."""
        raw_allowlist = (getattr(self.settings, "STORAGE_MIGRATION_ALLOW_LOCAL_ROOTS", "") or "").strip()
        roots: List[Path] = []
        if raw_allowlist:
            for item in raw_allowlist.split(","):
                entry = item.strip()
                if not entry:
                    continue
                canon = self.media.canonicalize_uri(entry)
                parsed = self.media.parse_uri(canon)
                if parsed.scheme in _LOCAL_SCHEMES:
                    roots.append(Path(parsed.fsspec_path).resolve())
            return roots

        # Default allowlist: configured STORAGE_ROOT_URI + active DICOMConfiguration local roots
        default_uri = self.media.canonicalize_uri(self.settings.STORAGE_ROOT_URI)
        parsed_default = self.media.parse_uri(default_uri)
        if parsed_default.scheme in _LOCAL_SCHEMES:
            roots.append(Path(parsed_default.fsspec_path).resolve())

        try:
            query = """
            MATCH (c:DICOMConfiguration)
            WHERE (c.Action IS NULL OR c.Action <> 'DELETE')
              AND c.storage_root_uri IS NOT NULL
              AND trim(c.storage_root_uri) <> ''
            RETURN c.storage_root_uri AS storage_root_uri
            """
            driver = self.client.get_sync_driver()
            with driver.session(database=self.client.settings.DB_DATABASE) as session:
                for rec in session.run(query):
                    cfg_uri = str(rec.get("storage_root_uri") or "").strip()
                    if not cfg_uri or "*" in cfg_uri:
                        continue
                    canon = self.media.canonicalize_uri(cfg_uri)
                    parsed = self.media.parse_uri(canon)
                    if parsed.scheme in _LOCAL_SCHEMES:
                        roots.append(Path(parsed.fsspec_path).resolve())
        except Exception as exc:
            logger.debug("migration_allowlist_config_lookup_skipped", error=str(exc))

        return roots

    def _validate_local_root_allowed(self, local_uri: str, enforce_allowlist: bool = True) -> None:
        if not enforce_allowlist:
            return
        allowed = self._get_allowed_local_roots_sync()
        if not allowed:
            return
        parsed = self.media.parse_uri(local_uri)
        if parsed.scheme not in _LOCAL_SCHEMES:
            return
        target = Path(parsed.fsspec_path).resolve()
        for root in allowed:
            try:
                if target == root or target.is_relative_to(root):
                    return
            except ValueError:
                continue
        raise ValueError(
            f"Local storage path '{target}' is outside the allowed migration roots. "
            "Configure GOSMART_GS_STORAGE_MIGRATION_ALLOW_LOCAL_ROOTS to permit it."
        )

    def _validate_cloud_tls(self, scheme: StorageScheme) -> None:
        """Reject plain HTTP cloud endpoint overrides unless DEV_MODE is enabled."""
        if getattr(self.settings, "DEV_MODE", False):
            return
        opts = self.media.get_cloud_storage_options(scheme)
        endpoint = opts.get("endpoint_url") or (opts.get("client_kwargs") or {}).get("endpoint_url")
        if isinstance(endpoint, str) and endpoint.lower().startswith("http://"):
            raise ValueError(f"Insecure HTTP endpoint '{endpoint}' is disallowed for {scheme.value} outside DEV_MODE.")

    def validate_migration_pair(
        self,
        source_root_uri: str,
        dest_root_uri: str,
        enforce_allowlist: bool = True,
    ) -> Tuple[str, str, MigrationDirection]:
        """Validate and canonicalize source/destination roots and determine direction."""
        raw_src = (source_root_uri or "").strip()
        raw_dst = (dest_root_uri or "").strip()
        if not raw_src or not raw_dst:
            raise ValueError("Both source_root_uri and dest_root_uri are required.")

        if raw_src.lower().startswith(_UNSUPPORTED_URL_PREFIXES):
            raise ValueError(f"Unsupported source storage URI scheme: {raw_src}")
        if raw_dst.lower().startswith(_UNSUPPORTED_URL_PREFIXES):
            raise ValueError(f"Unsupported destination storage URI scheme: {raw_dst}")

        canon_src = self.media.canonicalize_uri(raw_src).rstrip("/")
        canon_dst = self.media.canonicalize_uri(raw_dst).rstrip("/")

        parsed_src = self.media.parse_uri(canon_src)
        parsed_dst = self.media.parse_uri(canon_dst)

        src_is_local = parsed_src.scheme in _LOCAL_SCHEMES
        dst_is_local = parsed_dst.scheme in _LOCAL_SCHEMES
        src_is_cloud = parsed_src.scheme in _CLOUD_SCHEMES
        dst_is_cloud = parsed_dst.scheme in _CLOUD_SCHEMES

        if src_is_cloud and dst_is_cloud:
            raise ValueError(
                f"Cloud-to-cloud migration ({parsed_src.scheme.value} -> {parsed_dst.scheme.value}) is not supported."
            )
        if src_is_local and dst_is_local:
            raise ValueError(
                "Local-to-local migration is not supported; one endpoint must be cloud storage (gs://, s3://, az://)."
            )

        if src_is_local and dst_is_cloud:
            direction = MigrationDirection.LOCAL_TO_CLOUD
            self._validate_local_root_allowed(canon_src, enforce_allowlist=enforce_allowlist)
            self._validate_cloud_tls(parsed_dst.scheme)
        elif src_is_cloud and dst_is_local:
            direction = MigrationDirection.CLOUD_TO_LOCAL
            self._validate_local_root_allowed(canon_dst, enforce_allowlist=enforce_allowlist)
            self._validate_cloud_tls(parsed_src.scheme)
        else:
            raise ValueError(f"Unsupported storage scheme pair: {raw_src} -> {raw_dst}")

        return canon_src, canon_dst, direction

    def uri_matches_root(self, candidate_uri: str, canon_root_uri: str) -> Tuple[bool, str]:
        """Return (matches, relative_subpath) after canonicalizing candidate_uri against server CWD."""
        if not candidate_uri:
            return False, ""
        canon_cand = self.media.canonicalize_uri(candidate_uri)
        root_norm = canon_root_uri.rstrip("/")
        if canon_cand == root_norm:
            return True, ""
        prefix = f"{root_norm}/"
        if canon_cand.startswith(prefix):
            return True, canon_cand[len(prefix) :]
        return False, ""

    def derive_dest_uri(self, instance_storage_uri: str, source_root_uri: str, dest_root_uri: str) -> str:
        """Compute deterministic destination URI preserving relative subpath under dest_root_uri."""
        matches, rel_path = self.uri_matches_root(instance_storage_uri, source_root_uri)
        if not matches:
            raise ValueError(f"URI '{instance_storage_uri}' does not reside under source root '{source_root_uri}'")
        if not rel_path:
            # Fallback to basename if root matched an exact single object
            rel_path = Path(self.media.parse_uri(instance_storage_uri).fsspec_path).name
        return f"{dest_root_uri.rstrip('/')}/{rel_path.lstrip('/')}"

    def preflight_check_destination_sync(self, dest_root_uri: str) -> None:
        """Verify destination connectivity and write/delete permissions with a tiny probe object."""
        probe_name = f".gosmart_migration_probe_{uuid.uuid4().hex}"
        probe_uri = f"{dest_root_uri.rstrip('/')}/{probe_name}"
        self.media.write_sync(probe_uri, b"ok", content_type="text/plain")
        self.media.delete_sync(probe_uri)

    # -------------------------------------------------------------------------
    # Candidate Instance Queries (Paginated)
    # -------------------------------------------------------------------------

    def list_candidate_instances_sync(
        self,
        source_root_uri: str,
        *,
        group_id: Optional[str] = None,
        study_instance_uid: Optional[str] = None,
        test_id: Optional[str] = None,
        include_tests: bool = False,
        after_instance_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Query Neo4j for :Instance nodes whose canonicalized storage_uri resides under source_root_uri."""
        batch_limit = int(limit or getattr(self.settings, "STORAGE_MIGRATION_BATCH_SIZE", 100))
        canon_src_root = self.media.canonicalize_uri(source_root_uri).rstrip("/")

        # Build Cypher filtering optional scope parameters; canonical URI prefix match is performed in Python
        # so legacy relative two-slash URIs ('file://tmp/...') match consistently against server CWD.
        query = """
        MATCH (se:Series)-[:HAS_INSTANCE]->(i:Instance)
        WHERE (i.Action IS NULL OR i.Action <> 'DELETE')
          AND i.storage_uri IS NOT NULL
          AND trim(i.storage_uri) <> ''
          AND ($after_id IS NULL OR i.id > $after_id)
          AND (
            ($test_id IS NOT NULL AND i.test_id = $test_id)
            OR ($test_id IS NULL AND ($include_tests = true OR i.test_id IS NULL OR trim(i.test_id) = ''))
          )
        OPTIONAL MATCH (s:Study)-[:HAS_SERIES]->(se)
        OPTIONAL MATCH (s)-[:PERFORMED_AT]->(g_s:Group)
        OPTIONAL MATCH (p:Patient)-[:HAS_STUDY]->(s)
        OPTIONAL MATCH (p)-[:BELONGS_TO]->(g_p:Group)
        WITH i, s, collect(DISTINCT g_s.id) + collect(DISTINCT g_p.id) AS gids
        WHERE ($study_uid IS NULL OR s.study_instance_uid = $study_uid)
          AND ($group_id IS NULL OR $group_id IN gids)
        RETURN i.id AS id,
               i.sop_instance_uid AS sop_instance_uid,
               i.storage_uri AS storage_uri,
               i.file_size_bytes AS file_size_bytes,
               i.previous_storage_uri AS previous_storage_uri,
               i.content_sha256 AS content_sha256,
               i.test_id AS test_id
        ORDER BY i.id ASC
        """
        matched: List[Dict[str, Any]] = []
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            result = session.run(
                query,
                after_id=after_instance_id,
                test_id=test_id,
                include_tests=include_tests,
                study_uid=study_instance_uid,
                group_id=group_id,
            )
            for rec in result:
                data = rec.data()
                raw_uri = str(data.get("storage_uri") or "")
                is_match, rel_path = self.uri_matches_root(raw_uri, canon_src_root)
                if is_match:
                    data["canonical_source_uri"] = self.media.canonicalize_uri(raw_uri)
                    data["relative_subpath"] = rel_path
                    matched.append(data)
                    if len(matched) >= batch_limit:
                        break
        return matched

    # -------------------------------------------------------------------------
    # Planning / Dry-Run
    # -------------------------------------------------------------------------

    def plan_migration_sync(
        self,
        source_root_uri: str,
        dest_root_uri: str,
        *,
        group_id: Optional[str] = None,
        study_instance_uid: Optional[str] = None,
        test_id: Optional[str] = None,
        include_tests: bool = False,
        enforce_allowlist: bool = True,
    ) -> MigrationPlanResponse:
        """Build a dry-run migration plan reporting counts, bytes, missing sources, and collisions."""
        canon_src, canon_dst, direction = self.validate_migration_pair(
            source_root_uri, dest_root_uri, enforce_allowlist=enforce_allowlist
        )
        candidates = self.list_candidate_instances_sync(
            canon_src,
            group_id=group_id,
            study_instance_uid=study_instance_uid,
            test_id=test_id,
            include_tests=include_tests,
            limit=100_000,
        )

        total_bytes = 0
        missing_sources: List[str] = []
        seen_dests: set[str] = set()
        collisions: List[str] = []
        sample_mappings: List[Dict[str, Any]] = []

        for item in candidates:
            src_uri = item["canonical_source_uri"]
            dst_uri = self.derive_dest_uri(src_uri, canon_src, canon_dst)
            file_size = int(item.get("file_size_bytes") or 0)

            if dst_uri in seen_dests:
                collisions.append(dst_uri)
            seen_dests.add(dst_uri)

            exists = False
            try:
                exists = self.media.exists_sync(src_uri)
                if exists and file_size == 0:
                    meta = self.media.stat_sync(src_uri)
                    file_size = meta.size_bytes
            except Exception:
                exists = False

            if not exists:
                missing_sources.append(src_uri)
            else:
                total_bytes += file_size

            if len(sample_mappings) < 20:
                sample_mappings.append(
                    {
                        "instance_id": item["id"],
                        "sop_instance_uid": item.get("sop_instance_uid"),
                        "source_uri": item["storage_uri"],
                        "canonical_source_uri": src_uri,
                        "dest_uri": dst_uri,
                        "file_size_bytes": file_size,
                        "source_exists": exists,
                    }
                )

        return MigrationPlanResponse(
            source_root_uri=canon_src,
            dest_root_uri=canon_dst,
            direction=direction,
            total_count=len(candidates),
            total_bytes=total_bytes,
            missing_source_count=len(missing_sources),
            collision_count=len(collisions),
            sample_mappings=sample_mappings,
            missing_sources_sample=missing_sources[:20],
            collisions_sample=collisions[:20],
        )

    # -------------------------------------------------------------------------
    # Job & Failure Node Persistence
    # -------------------------------------------------------------------------

    def create_job_sync(
        self,
        source_root_uri: str,
        dest_root_uri: str,
        *,
        verify_mode: VerifyMode = VerifyMode.ZERO_EGRESS,
        delete_source: bool = False,
        invalidate_representations: bool = True,
        group_id: Optional[str] = None,
        study_instance_uid: Optional[str] = None,
        acted_by: str = "system",
        test_id: Optional[str] = None,
        job_key: Optional[str] = None,
        enforce_allowlist: bool = True,
    ) -> StorageMigrationJobNode:
        """Create and persist a new StorageMigrationJob node in Neo4j."""
        canon_src, canon_dst, direction = self.validate_migration_pair(
            source_root_uri, dest_root_uri, enforce_allowlist=enforce_allowlist
        )
        effective_key = job_key or f"mig-{uuid.uuid4().hex[:12]}"
        job = StorageMigrationJobNode(
            job_key=effective_key,
            source_root_uri=canon_src,
            dest_root_uri=canon_dst,
            direction=direction,
            status=MigrationStatus.PENDING,
            verify_mode=verify_mode,
            delete_source=delete_source,
            invalidate_representations=invalidate_representations,
            group_id=group_id,
            study_instance_uid=study_instance_uid,
            ActedBy=acted_by,
            test_id=test_id,
        )
        query = """
        MERGE (j:StorageMigrationJob {id: $id})
        ON CREATE SET j.job_key = $job_key,
                      j.source_root_uri = $source_root_uri,
                      j.dest_root_uri = $dest_root_uri,
                      j.direction = $direction,
                      j.status = $status,
                      j.verify_mode = $verify_mode,
                      j.delete_source = $delete_source,
                      j.invalidate_representations = $invalidate_representations,
                      j.dry_run = $dry_run,
                      j.group_id = $group_id,
                      j.study_instance_uid = $study_instance_uid,
                      j.total_count = 0,
                      j.completed_count = 0,
                      j.skipped_count = 0,
                      j.failed_count = 0,
                      j.source_deleted_count = 0,
                      j.representations_invalidated_count = 0,
                      j.bytes_transferred = 0,
                      j.test_id = $test_id,
                      j.Action = 'CREATE',
                      j.ActedBy = $acted_by,
                      j.ActedAt = datetime({timezone: 'UTC'}),
                      j.CreatedAt = datetime({timezone: 'UTC'}),
                      j.UpdatedAt = datetime({timezone: 'UTC'})
        RETURN properties(j) AS job
        """
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            session.run(
                query,
                id=job.id,
                job_key=job.job_key,
                source_root_uri=job.source_root_uri,
                dest_root_uri=job.dest_root_uri,
                direction=job.direction.value,
                status=job.status.value,
                verify_mode=job.verify_mode.value,
                delete_source=job.delete_source,
                invalidate_representations=job.invalidate_representations,
                dry_run=job.dry_run,
                group_id=job.group_id,
                study_instance_uid=job.study_instance_uid,
                test_id=job.test_id,
                acted_by=job.ActedBy,
            )
        return job

    def update_job_sync(self, job_id: str, acted_by: str = "system", **fields: Any) -> Optional[Dict[str, Any]]:
        """Update status, counters, cursor, or error summary on a StorageMigrationJob node."""
        allowed = {
            "status",
            "last_cursor_instance_id",
            "total_count",
            "completed_count",
            "skipped_count",
            "failed_count",
            "source_deleted_count",
            "representations_invalidated_count",
            "bytes_transferred",
            "error_summary",
        }
        set_clauses = [
            "j.Action = 'UPDATE'",
            "j.ActedBy = $acted_by",
            "j.ActedAt = datetime({timezone: 'UTC'})",
            "j.UpdatedAt = datetime({timezone: 'UTC'})",
        ]
        params: Dict[str, Any] = {"id": job_id, "acted_by": acted_by}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if isinstance(value, MigrationStatus):
                value = value.value
            set_clauses.append(f"j.{key} = ${key}")
            params[key] = value

        query = f"""
        MATCH (j:StorageMigrationJob {{id: $id}})
        SET {", ".join(set_clauses)}
        RETURN properties(j) AS job
        """
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            rec = session.run(query, **params).single()
            if not rec:
                return None
            return _node_props_to_job_dict(rec["job"])

    def get_job_sync(self, job_id: str) -> Optional[Dict[str, Any]]:
        query = """
        MATCH (j:StorageMigrationJob)
        WHERE j.id = $id OR j.job_key = $id
        RETURN properties(j) AS job
        LIMIT 1
        """
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            rec = session.run(query, id=job_id).single()
            return _node_props_to_job_dict(rec["job"]) if rec else None

    def list_jobs_sync(
        self,
        *,
        limit: int = 50,
        include_tests: bool = False,
        test_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        query = """
        MATCH (j:StorageMigrationJob)
        WHERE (
            ($test_id IS NOT NULL AND j.test_id = $test_id)
            OR ($test_id IS NULL AND ($include_tests = true OR j.test_id IS NULL OR trim(j.test_id) = ''))
          )
        RETURN properties(j) AS job
        ORDER BY j.CreatedAt DESC
        LIMIT $limit
        """
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            return [
                _node_props_to_job_dict(r["job"])
                for r in session.run(query, limit=limit, include_tests=include_tests, test_id=test_id)
            ]

    def record_failure_sync(
        self,
        *,
        job_id: str,
        instance_id: str,
        sop_instance_uid: Optional[str],
        source_uri: str,
        dest_uri: str,
        attempts: int,
        error_type: str,
        error_message: str,
        acted_by: str = "system",
        test_id: Optional[str] = None,
    ) -> StorageMigrationFailureNode:
        """Upsert a StorageMigrationFailure node (only called when an object permanently fails)."""
        node = StorageMigrationFailureNode(
            job_id=job_id,
            instance_id=instance_id,
            sop_instance_uid=sop_instance_uid,
            source_uri=source_uri,
            dest_uri=dest_uri,
            attempts=max(1, attempts),
            error_type=error_type,
            error_message=error_message[:2000],
            resolved=False,
            ActedBy=acted_by,
            test_id=test_id,
        )
        query = """
        MERGE (f:StorageMigrationFailure {id: $id})
        ON CREATE SET f.job_id = $job_id,
                      f.instance_id = $instance_id,
                      f.sop_instance_uid = $sop_instance_uid,
                      f.source_uri = $source_uri,
                      f.dest_uri = $dest_uri,
                      f.attempts = $attempts,
                      f.error_type = $error_type,
                      f.error_message = $error_message,
                      f.resolved = false,
                      f.test_id = $test_id,
                      f.Action = 'CREATE',
                      f.ActedBy = $acted_by,
                      f.ActedAt = datetime({timezone: 'UTC'}),
                      f.CreatedAt = datetime({timezone: 'UTC'}),
                      f.UpdatedAt = datetime({timezone: 'UTC'})
        ON MATCH SET  f.attempts = $attempts,
                      f.error_type = $error_type,
                      f.error_message = $error_message,
                      f.resolved = false,
                      f.Action = 'UPDATE',
                      f.ActedBy = $acted_by,
                      f.ActedAt = datetime({timezone: 'UTC'}),
                      f.UpdatedAt = datetime({timezone: 'UTC'})
        RETURN f.id AS id
        """
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            session.run(
                query,
                id=node.id,
                job_id=node.job_id,
                instance_id=node.instance_id,
                sop_instance_uid=node.sop_instance_uid,
                source_uri=node.source_uri,
                dest_uri=node.dest_uri,
                attempts=node.attempts,
                error_type=node.error_type,
                error_message=node.error_message,
                test_id=node.test_id,
                acted_by=node.ActedBy,
            )
        return node

    def mark_failure_resolved_sync(self, failure_id: str, acted_by: str = "system") -> None:
        query = """
        MATCH (f:StorageMigrationFailure {id: $id})
        SET f.resolved = true,
            f.Action = 'UPDATE',
            f.ActedBy = $acted_by,
            f.ActedAt = datetime({timezone: 'UTC'}),
            f.UpdatedAt = datetime({timezone: 'UTC'})
        """
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            session.run(query, id=failure_id, acted_by=acted_by)

    def list_failures_sync(
        self,
        job_id: str,
        *,
        include_resolved: bool = False,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        query = """
        MATCH (f:StorageMigrationFailure {job_id: $job_id})
        WHERE ($include_resolved = true OR f.resolved = false)
        RETURN properties(f) AS failure
        ORDER BY f.CreatedAt ASC
        LIMIT $limit
        """
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            return [
                _node_props_to_failure_dict(r["failure"])
                for r in session.run(query, job_id=job_id, include_resolved=include_resolved, limit=limit)
            ]

    # -------------------------------------------------------------------------
    # Atomic Conditional Graph Commit (Never Clobbers Concurrent Ingress)
    # -------------------------------------------------------------------------

    def commit_instance_uri_sync(
        self,
        *,
        instance_id: str,
        expected_src_uri: str,
        dest_uri: str,
        sha256: Optional[str],
        invalidate_representations: bool = True,
        acted_by: str = "system",
    ) -> Tuple[bool, int]:
        """Atomically update :Instance and :HAS_INSTANCE storage_uri if unchanged since copy began.

        Returns (updated, invalidated_representation_count).
        Does NOT mutate historical :TransferStatus nodes.
        """
        query = """
        MATCH (se:Series)-[r:HAS_INSTANCE]->(i:Instance {id: $instance_id})
        WHERE i.storage_uri = $expected_src_uri
        SET i.previous_storage_uri = i.storage_uri,
            i.storage_uri = $dest_uri,
            i.content_sha256 = coalesce($sha256, i.content_sha256),
            i.storage_migrated_at = datetime({timezone: 'UTC'}),
            i.Action = 'UPDATE',
            i.ActedAt = datetime({timezone: 'UTC'}),
            i.ActedBy = $acted_by,
            i.UpdatedAt = datetime({timezone: 'UTC'}),
            r.storage_uri = $dest_uri,
            r.UpdatedAt = datetime({timezone: 'UTC'})
        WITH se, i
        OPTIONAL MATCH (se)-[rep:HAS_REPRESENTATION]->(i)
          WHERE $invalidate_representations = true
            AND (rep.Action IS NULL OR rep.Action <> 'DELETE')
        FOREACH (target IN CASE WHEN rep IS NOT NULL THEN [rep] ELSE [] END |
            SET target.Action = 'DELETE',
                target.ActedAt = datetime({timezone: 'UTC'}),
                target.ActedBy = $acted_by,
                target.UpdatedAt = datetime({timezone: 'UTC'})
        )
        RETURN i.id AS updated_id, count(rep) AS invalidated_count
        """
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            rec = session.run(
                query,
                instance_id=instance_id,
                expected_src_uri=expected_src_uri,
                dest_uri=dest_uri,
                sha256=sha256,
                invalidate_representations=invalidate_representations,
                acted_by=acted_by,
            ).single()
            if not rec or not rec.get("updated_id"):
                return False, 0
            return True, int(rec.get("invalidated_count") or 0)

    # -------------------------------------------------------------------------
    # Single-Item Migration Execution (Used by StorageMigrationWorkerActor)
    # -------------------------------------------------------------------------

    def migrate_single_instance_sync(
        self,
        *,
        job_id: str,
        instance: Dict[str, Any],
        source_root_uri: str,
        dest_root_uri: str,
        verify_mode: str = "zero_egress",
        delete_source: bool = False,
        invalidate_representations: bool = True,
        bandwidth_limiter: Optional[Callable[[int], None]] = None,
        acted_by: str = "system",
        test_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Migrate one :Instance byte-for-byte without DICOM parsing or blocking on corrupt content."""
        instance_id = str(instance["id"])
        sop_uid = instance.get("sop_instance_uid")
        raw_src_uri = str(instance["storage_uri"])
        canon_src_uri = self.media.canonicalize_uri(raw_src_uri)
        dest_uri = self.derive_dest_uri(canon_src_uri, source_root_uri, dest_root_uri)
        expected_size = instance.get("file_size_bytes")

        try:
            # Idempotency fast path: if destination already exists with matching size, skip re-upload
            already_present = False
            copy_result: Dict[str, Any] = {"bytes_copied": 0, "sha256": None, "attempts": 1}
            if self.media.exists_sync(dest_uri):
                dst_meta = self.media.stat_sync(dest_uri)
                src_size: Optional[int] = int(expected_size) if expected_size else None
                if src_size is None and self.media.exists_sync(canon_src_uri):
                    src_size = self.media.stat_sync(canon_src_uri).size_bytes
                if src_size is not None and dst_meta.size_bytes == src_size:
                    already_present = True
                    copy_result = {
                        "bytes_copied": 0,
                        "sha256": instance.get("content_sha256"),
                        "attempts": 0,
                    }

            if not already_present:
                copy_result = self.media.stream_copy_and_verify_sync(
                    canon_src_uri,
                    dest_uri,
                    verify_mode=verify_mode,
                    bandwidth_limiter=bandwidth_limiter,
                )

            updated, invalidated_reps = self.commit_instance_uri_sync(
                instance_id=instance_id,
                expected_src_uri=raw_src_uri,
                dest_uri=dest_uri,
                sha256=copy_result.get("sha256"),
                invalidate_representations=invalidate_representations,
                acted_by=acted_by,
            )

            if not updated:
                return {
                    "outcome": "SKIPPED_CONCURRENT",
                    "instance_id": instance_id,
                    "bytes_copied": int(copy_result.get("bytes_copied") or 0),
                    "representations_invalidated": 0,
                    "source_deleted": False,
                }

            source_deleted = False
            if delete_source:
                try:
                    source_deleted = self.media.delete_sync(canon_src_uri)
                except Exception as del_err:
                    logger.warning(
                        "migration_source_delete_failed",
                        job_id=job_id,
                        instance_id=instance_id,
                        source_uri=canon_src_uri,
                        error=str(del_err),
                    )

            return {
                "outcome": "SKIPPED_ALREADY_MIGRATED" if already_present else "COMPLETED",
                "instance_id": instance_id,
                "bytes_copied": int(copy_result.get("bytes_copied") or 0),
                "representations_invalidated": invalidated_reps,
                "source_deleted": source_deleted,
            }
        except Exception as exc:
            self.record_failure_sync(
                job_id=job_id,
                instance_id=instance_id,
                sop_instance_uid=sop_uid,
                source_uri=canon_src_uri,
                dest_uri=dest_uri,
                attempts=int(getattr(self.settings, "STORAGE_MIGRATION_MAX_RETRIES", 3)) + 1,
                error_type=type(exc).__name__,
                error_message=str(exc),
                acted_by=acted_by,
                test_id=test_id,
            )
            return {
                "outcome": "FAILED",
                "instance_id": instance_id,
                "bytes_copied": 0,
                "representations_invalidated": 0,
                "source_deleted": False,
                "error": str(exc),
            }

    # -------------------------------------------------------------------------
    # Reconciliation, Rollback & Source Purge
    # -------------------------------------------------------------------------

    def reconcile_sync(
        self,
        source_root_uri: str,
        dest_root_uri: str,
        *,
        include_tests: bool = False,
        test_id: Optional[str] = None,
        enforce_allowlist: bool = True,
    ) -> MigrationReconcileResponse:
        """Compare Neo4j :Instance records against source and destination storage."""
        canon_src, canon_dst, _ = self.validate_migration_pair(
            source_root_uri, dest_root_uri, enforce_allowlist=enforce_allowlist
        )
        remaining_src = self.list_candidate_instances_sync(
            canon_src, include_tests=include_tests, test_id=test_id, limit=100_000
        )
        migrated_dst = self.list_candidate_instances_sync(
            canon_dst, include_tests=include_tests, test_id=test_id, limit=100_000
        )

        db_only_orphans: List[str] = []
        size_mismatches: List[Dict[str, Any]] = []
        referenced_dst_uris: set[str] = set()

        for item in migrated_dst:
            uri = item["canonical_source_uri"]
            referenced_dst_uris.add(uri)
            try:
                if not self.media.exists_sync(uri):
                    db_only_orphans.append(uri)
                else:
                    expected_sz = item.get("file_size_bytes")
                    if expected_sz:
                        meta = self.media.stat_sync(uri)
                        if int(meta.size_bytes) != int(expected_sz):
                            size_mismatches.append(
                                {
                                    "uri": uri,
                                    "expected_bytes": int(expected_sz),
                                    "actual_bytes": int(meta.size_bytes),
                                }
                            )
            except Exception:
                db_only_orphans.append(uri)

        storage_only_orphans: List[str] = []
        try:
            dst_files = self.media.list_files_sync(canon_dst, recursive=True)
            for f_uri in dst_files:
                canon_f = self.media.canonicalize_uri(f_uri)
                if "/cache/" in canon_f:
                    continue
                if canon_f not in referenced_dst_uris:
                    storage_only_orphans.append(canon_f)
        except Exception as exc:
            logger.debug("reconcile_list_dst_skipped", uri=canon_dst, error=str(exc))

        return MigrationReconcileResponse(
            source_root_uri=canon_src,
            dest_root_uri=canon_dst,
            remaining_source_instances=len(remaining_src),
            migrated_dest_instances=len(migrated_dst),
            db_only_orphans=db_only_orphans[:100],
            storage_only_orphans=storage_only_orphans[:100],
            size_mismatches=size_mismatches[:100],
        )

    def purge_source_for_job_sync(self, job_id: str, acted_by: str = "system") -> Dict[str, Any]:
        """Delete source objects for instances confirmed migrated by this job."""
        job = self.get_job_sync(job_id)
        if not job:
            raise ValueError(f"Migration job not found: {job_id}")
        canon_src = job["source_root_uri"]
        canon_dst = job["dest_root_uri"]

        query = """
        MATCH (i:Instance)
        WHERE (i.Action IS NULL OR i.Action <> 'DELETE')
          AND i.previous_storage_uri IS NOT NULL
          AND i.storage_uri IS NOT NULL
        RETURN i.id AS id,
               i.previous_storage_uri AS previous_storage_uri,
               i.storage_uri AS storage_uri,
               i.file_size_bytes AS file_size_bytes
        """
        deleted = 0
        skipped = 0
        errors = 0
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            for rec in session.run(query):
                data = rec.data()
                prev_ok, _ = self.uri_matches_root(str(data["previous_storage_uri"]), canon_src)
                curr_ok, _ = self.uri_matches_root(str(data["storage_uri"]), canon_dst)
                if not (prev_ok and curr_ok):
                    continue
                curr_uri = self.media.canonicalize_uri(str(data["storage_uri"]))
                prev_uri = self.media.canonicalize_uri(str(data["previous_storage_uri"]))
                try:
                    if not self.media.exists_sync(curr_uri):
                        skipped += 1
                        continue
                    expected_sz = data.get("file_size_bytes")
                    if expected_sz and self.media.stat_sync(curr_uri).size_bytes != int(expected_sz):
                        skipped += 1
                        continue
                    if self.media.delete_sync(prev_uri):
                        deleted += 1
                    else:
                        skipped += 1
                except Exception as exc:
                    errors += 1
                    logger.warning("purge_source_delete_failed", job_id=job_id, uri=prev_uri, error=str(exc))

        self.update_job_sync(
            job_id,
            acted_by=acted_by,
            source_deleted_count=int(job.get("source_deleted_count", 0)) + deleted,
        )
        record_audit(
            action=AuditAction.STORAGE_SOURCE_PURGED,
            actor_id=f"user:{acted_by}",
            actor=acted_by,
            target_id=f"storage_migration_job:{job_id}",
            target=f"Migration Job {job_id}",
            status_code=200 if errors == 0 else 207,
            status_message=f"Purged {deleted} source objects (skipped={skipped}, errors={errors})",
            severity="INFO" if errors == 0 else "WARNING",
            result="Source purge completed",
            details={"job_id": job_id, "deleted": deleted, "skipped": skipped, "errors": errors},
            test_id=job.get("test_id"),
        )
        return {"job_id": job_id, "deleted": deleted, "skipped": skipped, "errors": errors}

    def rollback_job_sync(self, job_id: str, acted_by: str = "system") -> Dict[str, Any]:
        """Restore :Instance and :HAS_INSTANCE URIs from previous_storage_uri where source still exists."""
        job = self.get_job_sync(job_id)
        if not job:
            raise ValueError(f"Migration job not found: {job_id}")
        canon_src = job["source_root_uri"]
        canon_dst = job["dest_root_uri"]

        query = """
        MATCH (se:Series)-[r:HAS_INSTANCE]->(i:Instance)
        WHERE (i.Action IS NULL OR i.Action <> 'DELETE')
          AND i.previous_storage_uri IS NOT NULL
          AND i.storage_uri IS NOT NULL
        RETURN i.id AS id,
               i.previous_storage_uri AS previous_storage_uri,
               i.storage_uri AS storage_uri
        """
        restore_cypher = """
        MATCH (se:Series)-[r:HAS_INSTANCE]->(i:Instance {id: $instance_id})
        WHERE i.storage_uri = $current_uri
        SET i.storage_uri = $previous_uri,
            i.previous_storage_uri = $current_uri,
            i.Action = 'UPDATE',
            i.ActedAt = datetime({timezone: 'UTC'}),
            i.ActedBy = $acted_by,
            i.UpdatedAt = datetime({timezone: 'UTC'}),
            r.storage_uri = $previous_uri,
            r.UpdatedAt = datetime({timezone: 'UTC'})
        RETURN i.id AS restored_id
        """
        restored = 0
        skipped = 0
        driver = self.client.get_sync_driver()
        with driver.session(database=self.client.settings.DB_DATABASE) as session:
            rows = [r.data() for r in session.run(query)]
            for data in rows:
                prev_ok, _ = self.uri_matches_root(str(data["previous_storage_uri"]), canon_src)
                curr_ok, _ = self.uri_matches_root(str(data["storage_uri"]), canon_dst)
                if not (prev_ok and curr_ok):
                    continue
                prev_canon = self.media.canonicalize_uri(str(data["previous_storage_uri"]))
                if not self.media.exists_sync(prev_canon):
                    skipped += 1
                    continue
                rec = session.run(
                    restore_cypher,
                    instance_id=data["id"],
                    current_uri=data["storage_uri"],
                    previous_uri=data["previous_storage_uri"],
                    acted_by=acted_by,
                ).single()
                if rec and rec.get("restored_id"):
                    restored += 1
                else:
                    skipped += 1

        record_audit(
            action=AuditAction.STORAGE_MIGRATION_CANCELLED,
            actor_id=f"user:{acted_by}",
            actor=acted_by,
            target_id=f"storage_migration_job:{job_id}",
            target=f"Migration Job {job_id}",
            status_code=200,
            status_message=f"Rolled back {restored} instance URIs (skipped={skipped})",
            severity="INFO",
            result="Rollback completed",
            details={"job_id": job_id, "restored": restored, "skipped": skipped},
            test_id=job.get("test_id"),
        )
        return {"job_id": job_id, "restored": restored, "skipped": skipped}


storage_migration_service = StorageMigrationService()

__all__ = [
    "StorageMigrationService",
    "storage_migration_service",
]
