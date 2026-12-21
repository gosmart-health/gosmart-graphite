"""Unit tests for bidirectional (local <-> cloud) storage migration prerequisites, service, actor, API, and MCP."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fsspec
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from gosmart_graphite.actor.storage_migration_actor import StorageMigrationActor
from gosmart_graphite.actor.store_scu_actor import DicomStoreWorkerActor
from gosmart_graphite.api.v1.endpoints.storage import router as storage_router
from gosmart_graphite.core.auth_dependency import get_current_user
from gosmart_graphite.core.config import Settings
from gosmart_graphite.model.media import StorageScheme
from gosmart_graphite.model.storage_migration import (
    MigrationDirection,
    MigrationStatus,
    StorageMigrationFailureNode,
    StorageMigrationJobNode,
)
from gosmart_graphite.service import mcp_service
from gosmart_graphite.service.dicom_service import dicom_service
from gosmart_graphite.service.media_service import MediaService
from gosmart_graphite.service.storage_migration_service import StorageMigrationService


class _MemoryBucketFS(fsspec.filesystem("memory").__class__):
    """Isolated in-memory filesystem subclass for mocking gs:// and s3:// buckets."""


def _make_memory_media(
    tmp_path: Path, settings: Settings | None = None
) -> tuple[MediaService, fsspec.AbstractFileSystem]:
    ms = MediaService(settings=settings or Settings(STORAGE_ROOT_URI=f"file://{tmp_path.as_posix()}"))
    mem_fs = fsspec.filesystem("memory")
    ms.register_fs_override("gs", mem_fs)
    ms.register_fs_override("s3", mem_fs)
    return ms, mem_fs


# -----------------------------------------------------------------------------
# 1. MediaService Prerequisites & Byte-Exact Streaming Copy
# -----------------------------------------------------------------------------


def test_canonicalize_relative_file_uri(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    ms = MediaService()
    legacy_rel = "file://tmp/graphite/MOCK/1.2.3.dcm"
    assert (
        ms.canonicalize_uri(legacy_rel) == f"file://{(tmp_path / 'tmp/graphite/MOCK/1.2.3.dcm').resolve().as_posix()}"
    )

    abs_uri = f"file://{(tmp_path / 'a.dcm').resolve().as_posix()}"
    assert ms.canonicalize_uri(abs_uri) == abs_uri
    assert ms.canonicalize_uri("gs://my-bucket/prefix/a.dcm") == "gs://my-bucket/prefix/a.dcm"


def test_cloud_credentials_read_from_settings_and_aws_profile(monkeypatch: pytest.MonkeyPatch):
    for key in (
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_PROFILE",
        "AWS_DEFAULT_REGION",
    ):
        monkeypatch.delenv(key, raising=False)

    cfg = Settings(
        GOOGLE_APPLICATION_CREDENTIALS=SecretStr("/tmp/gcp-sa.json"),
        GOOGLE_CLOUD_PROJECT="proj-123",
        AWS_ACCESS_KEY_ID="AKIA_TEST",
        AWS_SECRET_ACCESS_KEY=SecretStr("SECRET_TEST"),
        AWS_PROFILE="graphite-dev",
        AWS_DEFAULT_REGION="us-west-2",
    )
    ms = MediaService(settings=cfg)

    gcs_opts = ms.get_cloud_storage_options(StorageScheme.GCS)
    assert gcs_opts["token"] == "/tmp/gcp-sa.json"
    assert gcs_opts["project"] == "proj-123"

    s3_opts = ms.get_cloud_storage_options(StorageScheme.S3)
    assert s3_opts["key"] == "AKIA_TEST"
    assert s3_opts["secret"] == "SECRET_TEST"
    assert s3_opts["profile"] == "graphite-dev"
    assert s3_opts["client_kwargs"]["region_name"] == "us-west-2"


def test_stream_copy_preserves_corrupt_and_non_dicom_bytes(tmp_path: Path):
    """Corrupted or non-DICOM media assets must migrate byte-for-byte without DICOM validation."""
    ms, _ = _make_memory_media(tmp_path)
    src_file = tmp_path / "corrupt_and_weird.bin"
    payload = b"\x00\xffNOT_A_DICOM_FILE_CORRUPTED_HEADER" * 512
    src_file.write_bytes(payload)
    expected_sha = hashlib.sha256(payload).hexdigest()

    dst_uri = "gs://test-bucket-mig/corrupt/corrupt_and_weird.bin"
    result = ms.stream_copy_and_verify_sync(
        f"file://{src_file.as_posix()}",
        dst_uri,
        chunk_bytes=64 * 1024,
        verify_mode="zero_egress",
    )
    assert result["verified"] is True
    assert result["bytes_copied"] == len(payload)
    assert result["sha256"] == expected_sha
    assert ms.read_sync(dst_uri) == payload
    # Source must remain intact after copy
    assert src_file.exists()

    # Round-trip back to local via atomic .part rename with sha256_readback
    restored = tmp_path / "restored" / "corrupt_and_weird.bin"
    rb_res = ms.stream_copy_and_verify_sync(
        dst_uri,
        f"file://{restored.as_posix()}",
        verify_mode="sha256_readback",
    )
    assert rb_res["verified"] is True
    assert rb_res["sha256"] == expected_sha
    assert restored.read_bytes() == payload
    assert list((tmp_path / "restored").glob("*.part")) == []


def test_dicom_service_get_storage_path_guards_cloud_uri():
    ds_svc = dicom_service.__class__(settings=Settings(STORAGE_ROOT_URI="gs://some-bucket/root"))
    with pytest.raises(ValueError, match="cloud storage"):
        ds_svc.get_storage_path()


def test_store_scu_actor_resolves_cloud_uri(tmp_path: Path):
    """DicomStoreWorkerActor must read gs:// URIs via media_service instead of stripping file://."""
    ms, _ = _make_memory_media(tmp_path)
    ds = dicom_service.create_mock_dicom(patient_id="PT-CLOUD-1", modality="CT")
    cloud_uri = "gs://scu-test-bucket/instance1.dcm"
    ms.write_dicom_sync(cloud_uri, ds)

    worker_ref = DicomStoreWorkerActor.start(worker_id=0)
    try:
        worker = worker_ref.proxy()._actor if hasattr(worker_ref.proxy(), "_actor") else None
        # Direct instantiation check avoids touching private proxy internals
        instance = DicomStoreWorkerActor(worker_id=0)
        with patch("gosmart_graphite.actor.store_scu_actor.media_service", ms):
            loaded_ds, uri_ref, size_bytes = instance._resolve_dataset(cloud_uri)
        assert loaded_ds is not None
        assert str(loaded_ds.SOPInstanceUID) == str(ds.SOPInstanceUID)
        assert uri_ref == cloud_uri
        assert size_bytes > 0
        _ = worker
    finally:
        worker_ref.stop()


# -----------------------------------------------------------------------------
# 2. StorageMigrationService Validation, Allowlist & Path Mapping
# -----------------------------------------------------------------------------


def test_validate_migration_pair_rules(tmp_path: Path):
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    cfg = Settings(
        STORAGE_ROOT_URI=f"file://{allowed_dir.as_posix()}",
        STORAGE_MIGRATION_ALLOW_LOCAL_ROOTS=f"{allowed_dir.as_posix()}",
        DEV_MODE=False,
    )
    ms, _ = _make_memory_media(tmp_path, settings=cfg)
    svc = StorageMigrationService(client=MagicMock(), media=ms, settings=cfg)

    # Local -> GCS allowed
    src, dst, direction = svc.validate_migration_pair(f"file://{allowed_dir.as_posix()}", "gs://bucket/prefix")
    assert direction == MigrationDirection.LOCAL_TO_CLOUD
    assert src == f"file://{allowed_dir.resolve().as_posix()}"
    assert dst == "gs://bucket/prefix"

    # S3 -> Local allowed
    _, _, rev_dir = svc.validate_migration_pair("s3://bucket/prefix", f"file://{allowed_dir.as_posix()}")
    assert rev_dir == MigrationDirection.CLOUD_TO_LOCAL

    # Cloud -> Cloud rejected
    with pytest.raises(ValueError, match="Cloud-to-cloud"):
        svc.validate_migration_pair("gs://bucket-a/p", "s3://bucket-b/p")

    # Local -> Local rejected
    with pytest.raises(ValueError, match="Local-to-local"):
        svc.validate_migration_pair(f"file://{allowed_dir.as_posix()}", f"file://{allowed_dir.as_posix()}/sub")

    # Unsupported scheme rejected
    with pytest.raises(ValueError, match="Unsupported source"):
        svc.validate_migration_pair("http://example.com/a.dcm", "gs://bucket/p")

    # Path outside allowlist rejected
    with pytest.raises(ValueError, match="outside the allowed migration roots"):
        svc.validate_migration_pair(f"file://{outside_dir.as_posix()}", "gs://bucket/p")


def test_derive_dest_uri_preserves_subpath(tmp_path: Path):
    ms, _ = _make_memory_media(tmp_path)
    svc = StorageMigrationService(client=MagicMock(), media=ms)
    src_root = f"file://{tmp_path.resolve().as_posix()}"
    dst_root = "gs://my-bucket/archive"

    inst_uri = f"file://{(tmp_path / 'AE_A' / 'sub' / '1.2.3.dcm').resolve().as_posix()}"
    assert svc.derive_dest_uri(inst_uri, src_root, dst_root) == "gs://my-bucket/archive/AE_A/sub/1.2.3.dcm"


def test_migrate_single_instance_records_failure_only_on_error(tmp_path: Path):
    ms, _ = _make_memory_media(tmp_path)
    svc = StorageMigrationService(client=MagicMock(), media=ms)
    src_root = f"file://{tmp_path.resolve().as_posix()}"
    dst_root = "gs://mig-unit-bucket/data"

    # Success case: commits URI, does not record failure, keeps source when delete_source=False
    ok_file = tmp_path / "MOCK" / "ok.dcm"
    ok_file.parent.mkdir(parents=True)
    ok_file.write_bytes(b"VALID_BYTES_12345")

    with (
        patch.object(svc, "commit_instance_uri_sync", return_value=(True, 2)) as mock_commit,
        patch.object(svc, "record_failure_sync") as mock_fail,
    ):
        res_ok = svc.migrate_single_instance_sync(
            job_id="job-1",
            instance={
                "id": "inst-ok",
                "sop_instance_uid": "1.2.3",
                "storage_uri": f"file://{ok_file.as_posix()}",
                "file_size_bytes": len(b"VALID_BYTES_12345"),
            },
            source_root_uri=src_root,
            dest_root_uri=dst_root,
            delete_source=False,
            invalidate_representations=True,
        )
    assert res_ok["outcome"] == "COMPLETED"
    assert res_ok["representations_invalidated"] == 2
    assert res_ok["source_deleted"] is False
    assert ok_file.exists()
    mock_commit.assert_called_once()
    mock_fail.assert_not_called()

    # Failure case: missing source writes StorageMigrationFailure record
    with patch.object(svc, "record_failure_sync") as mock_fail2:
        res_fail = svc.migrate_single_instance_sync(
            job_id="job-1",
            instance={
                "id": "inst-missing",
                "sop_instance_uid": "1.2.4",
                "storage_uri": f"file://{(tmp_path / 'MOCK' / 'missing.dcm').as_posix()}",
                "file_size_bytes": 100,
            },
            source_root_uri=src_root,
            dest_root_uri=dst_root,
        )
    assert res_fail["outcome"] == "FAILED"
    mock_fail2.assert_called_once()


def test_deterministic_job_and_failure_ids():
    j1 = StorageMigrationJobNode(
        job_key="same-key",
        source_root_uri="file:///tmp/a",
        dest_root_uri="gs://b/c",
        direction=MigrationDirection.LOCAL_TO_CLOUD,
        test_id="unit_mig",
    )
    j2 = StorageMigrationJobNode(
        job_key="same-key",
        source_root_uri="file:///tmp/a",
        dest_root_uri="gs://b/c",
        direction=MigrationDirection.LOCAL_TO_CLOUD,
        test_id="unit_mig",
    )
    assert j1.id == j2.id

    f1 = StorageMigrationFailureNode(
        job_id=j1.id,
        instance_id="inst-1",
        source_uri="file:///tmp/a/1.dcm",
        dest_uri="gs://b/c/1.dcm",
        error_message="boom",
        test_id="unit_mig",
    )
    f2 = StorageMigrationFailureNode(
        job_id=j1.id,
        instance_id="inst-1",
        source_uri="file:///tmp/a/1.dcm",
        dest_uri="gs://b/c/1.dcm",
        error_message="boom2",
        test_id="unit_mig",
    )
    assert f1.id == f2.id


# -----------------------------------------------------------------------------
# 3. StorageMigrationActor Lifecycle
# -----------------------------------------------------------------------------


def test_storage_migration_actor_ping_and_pause_cancel():
    fake_svc = MagicMock(spec=StorageMigrationService)
    fake_svc.get_job_sync.return_value = {"id": "job-x", "status": MigrationStatus.RUNNING.value}
    fake_svc.update_job_sync.return_value = {"id": "job-x", "status": MigrationStatus.PAUSING.value}

    actor_ref = StorageMigrationActor.start(service=fake_svc)
    try:
        ping = actor_ref.ask({"type": "PING"}, timeout=2.0)
        assert ping["status"] == "PONG"

        pause_res = actor_ref.ask({"type": "PAUSE_JOB", "job_id": "job-x", "acted_by": "tester"}, timeout=2.0)
        assert pause_res["success"] is True

        fake_svc.update_job_sync.return_value = {"id": "job-x", "status": MigrationStatus.CANCELLED.value}
        cancel_res = actor_ref.ask({"type": "CANCEL_JOB", "job_id": "job-x", "acted_by": "tester"}, timeout=2.0)
        assert cancel_res["success"] is True
    finally:
        actor_ref.stop()


# -----------------------------------------------------------------------------
# 4. API & MCP Admin RBAC Enforcement
# -----------------------------------------------------------------------------


def test_storage_api_requires_admin_role():
    app = FastAPI()
    app.include_router(storage_router, prefix="/api/v1")

    app.dependency_overrides[get_current_user] = lambda: {
        "id": "u-regular",
        "primary_email": "clinician@example.com",
        "system_roles": ["USER"],
    }
    client = TestClient(app)
    resp = client.get("/api/v1/storage/migrations")
    assert resp.status_code == 403

    app.dependency_overrides[get_current_user] = lambda: {
        "id": "u-admin",
        "primary_email": "admin@example.com",
        "system_roles": ["PLATFORM_ADMIN"],
    }
    with patch(
        "gosmart_graphite.api.v1.endpoints.storage.storage_migration_service.list_jobs_sync",
        return_value=[],
    ):
        resp_ok = client.get("/api/v1/storage/migrations")
    assert resp_ok.status_code == 200
    assert resp_ok.json() == []


def test_storage_mcp_requires_admin_role():
    token = mcp_service._current_mcp_user.set(
        {"id": "u-regular", "primary_email": "user@example.com", "system_roles": ["USER"]}
    )
    try:
        with pytest.raises(PermissionError, match="PLATFORM_ADMIN"):
            asyncio.run(mcp_service.plan_storage_migration("file:///tmp/a", "gs://b/c"))
    finally:
        mcp_service._current_mcp_user.reset(token)

    _ = SimpleNamespace  # keep import clean
