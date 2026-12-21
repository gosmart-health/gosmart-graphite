"""Pykka actor pool for on-demand DICOM transcoding, WADO JPEG rendering, and graph-backed caching."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pykka
from pydicom.dataset import Dataset
from pydicom.uid import JPEGBaseline8Bit

from gosmart_graphite.actor.audit_actor import record_audit
from gosmart_graphite.core.config import get_settings
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.model.graph import HasRepresentationRelation
from gosmart_graphite.model.media import StorageScheme
from gosmart_graphite.service.graph_service import graph_service
from gosmart_graphite.service.media_service import media_service
from gosmart_graphite.service.transcode_service import (
    CACHEABLE_COMPRESSED_TS_UIDS,
    build_dicom_transform_key,
    build_wado_cache_filename,
    build_wado_transform_key,
    get_transfer_syntax_name,
    transcode_service,
)

logger = get_logger("gosmart_gs.transcode_actor")


def _derive_cache_uri(primary_storage_uri: str, subfolder: str, filename: str) -> str:
    """Derive a storage-agnostic cache URI alongside the primary object's storage root."""
    parsed = media_service.parse_uri(primary_storage_uri)
    if parsed.scheme == StorageScheme.FILE:
        parent = Path(parsed.fsspec_path).parent
        return f"file://{(parent / 'cache' / subfolder / filename).as_posix()}"
    if parsed.scheme == StorageScheme.UNC:
        base = parsed.normalized_uri.rsplit("\\", 1)[0]
        return f"{base}\\cache\\{subfolder}\\{filename}"
    # Cloud object storage (gs://, s3://, az://, azure://)
    base = parsed.normalized_uri.rsplit("/", 1)[0]
    return f"{base}/cache/{subfolder}/{filename}"


class DicomTranscodeWorkerActor(pykka.ThreadingActor):
    """Worker actor executing blocking DICOM transcoding, WADO JPEG rendering, and cache persistence."""

    use_daemon_thread = True

    def __init__(self, worker_id: int) -> None:
        super().__init__()
        self.worker_id = worker_id
        self.settings = get_settings()

    def on_receive(self, message: Dict[str, Any]) -> Any:
        done_event: Optional[threading.Event] = message.get("_done_event")
        try:
            msg_type = str(message.get("type", "")).upper()
            if msg_type == "PING":
                return {"status": "PONG", "worker_id": self.worker_id}
            if msg_type == "GET_OR_TRANSCODE_DICOM":
                return self._handle_transcode_dicom(message)
            if msg_type == "GET_OR_RENDER_WADO_JPEG":
                return self._handle_render_wado_jpeg(message)
            return {"success": False, "error": f"Unknown message type: {msg_type}"}
        finally:
            if done_event is not None:
                done_event.set()

    def _handle_transcode_dicom(self, message: Dict[str, Any]) -> Dict[str, Any]:
        sop_uid: str = str(message.get("sop_instance_uid") or "")
        target_ts_uid: str = str(message.get("target_transfer_syntax_uid") or "")
        primary_storage_uri: Optional[str] = message.get("storage_uri")
        series_node_id: Optional[str] = message.get("series_node_id")
        instance_node_id: Optional[str] = message.get("instance_node_id")
        source_dataset: Optional[Dataset] = message.get("dataset")
        test_id: Optional[str] = message.get("test_id")
        acted_by: str = str(message.get("acted_by") or f"actor:transcode_worker_{self.worker_id}")
        jpeg_quality: int = int(message.get("jpeg_quality") or getattr(self.settings, "DICOM_JPEG_QUALITY", 90))

        if not target_ts_uid:
            return {"success": False, "error": "target_transfer_syntax_uid is required"}

        transform_key = build_dicom_transform_key(target_ts_uid)
        is_cacheable = target_ts_uid in CACHEABLE_COMPRESSED_TS_UIDS

        # 1. Check Neo4j :HAS_REPRESENTATION cache first for cacheable compressed targets
        if is_cacheable and sop_uid:
            cached_rep = graph_service.get_cached_representation_sync(sop_uid, transform_key, include_wado_fields=False)
            if cached_rep and cached_rep.get("storage_uri"):
                cached_uri = cached_rep["storage_uri"]
                try:
                    if media_service.exists_sync(cached_uri):
                        ds = media_service.read_dicom_sync(cached_uri)
                        return {
                            "success": True,
                            "cached": True,
                            "dataset": ds,
                            "storage_uri": cached_uri,
                            "transfer_syntax_uid": target_ts_uid,
                            "transfer_syntax_name": get_transfer_syntax_name(target_ts_uid),
                            "file_size_bytes": cached_rep.get("file_size_bytes"),
                        }
                except Exception as cache_err:
                    logger.warning(
                        "cached_dicom_representation_read_failed",
                        sop_uid=sop_uid,
                        cached_uri=cached_uri,
                        error=str(cache_err),
                    )

        # 2. Load source dataset (from caller or primary storage_uri)
        try:
            if source_dataset is not None:
                ds_in = source_dataset
            elif primary_storage_uri:
                ds_in = media_service.read_dicom_sync(primary_storage_uri)
            else:
                return {"success": False, "error": "Either storage_uri or dataset must be provided"}

            # 3. Transcode dataset
            ds_out = transcode_service.transcode_dataset(ds_in, target_ts_uid, jpeg_quality=jpeg_quality)
        except Exception as e:
            logger.error(
                "dicom_transcode_failed",
                sop_uid=sop_uid,
                target_ts_uid=target_ts_uid,
                error=str(e),
                exc_info=True,
            )
            return {"success": False, "error": str(e)}

        # 4. Persist to storage + Neo4j :HAS_REPRESENTATION when cacheable and graph IDs are known
        persisted_uri: Optional[str] = None
        file_size_bytes: Optional[int] = None
        ts_name = get_transfer_syntax_name(target_ts_uid)

        if is_cacheable and sop_uid and primary_storage_uri:
            try:
                cache_uri = _derive_cache_uri(primary_storage_uri, "dicom", f"{sop_uid}_{target_ts_uid}.dcm")
                persisted_uri = media_service.write_dicom_sync(cache_uri, ds_out)
                try:
                    meta = media_service.stat_sync(persisted_uri)
                    file_size_bytes = meta.size_bytes
                except Exception:
                    file_size_bytes = None

                # Resolve series/instance node IDs from graph if caller omitted them
                if not (series_node_id and instance_node_id):
                    inst_info = graph_service.get_instance_with_representations_sync(sop_uid)
                    if inst_info:
                        series_node_id = series_node_id or inst_info.get("series_node_id")
                        instance_node_id = instance_node_id or inst_info.get("instance_node_id")
                        test_id = test_id or inst_info.get("test_id")

                if series_node_id and instance_node_id:
                    rel = HasRepresentationRelation(
                        start_node_id=series_node_id,
                        end_node_id=instance_node_id,
                        representation_kind="DICOM_PART10",
                        transform_key=transform_key,
                        transfer_syntax_uid=target_ts_uid,
                        transfer_syntax_name=ts_name,
                        media_type="application/dicom",
                        storage_uri=persisted_uri,
                        file_size_bytes=file_size_bytes,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                    graph_service.save_representation_sync(rel)

                record_audit(
                    action=AuditAction.DICOM_INSTANCE_TRANSCODED,
                    actor_id=f"service:transcode_worker_{self.worker_id}",
                    actor=acted_by,
                    target_id=f"instance:{sop_uid}",
                    target=f"SOP Instance {sop_uid}",
                    status_code=200,
                    status_message=f"Transcoded and cached to {ts_name} ({target_ts_uid})",
                    severity="INFO",
                    result="DICOM transcode cached",
                    details={
                        "sop_instance_uid": sop_uid,
                        "transfer_syntax_uid": target_ts_uid,
                        "transfer_syntax_name": ts_name,
                        "storage_uri": persisted_uri,
                        "file_size_bytes": file_size_bytes,
                    },
                    test_id=test_id,
                )
            except Exception as persist_err:
                logger.warning(
                    "transcode_cache_persist_failed",
                    sop_uid=sop_uid,
                    target_ts_uid=target_ts_uid,
                    error=str(persist_err),
                )

        return {
            "success": True,
            "cached": False,
            "dataset": ds_out,
            "storage_uri": persisted_uri or primary_storage_uri,
            "transfer_syntax_uid": target_ts_uid,
            "transfer_syntax_name": ts_name,
            "file_size_bytes": file_size_bytes,
        }

    def _handle_render_wado_jpeg(self, message: Dict[str, Any]) -> Dict[str, Any]:
        sop_uid: str = str(message.get("sop_instance_uid") or "")
        primary_storage_uri: Optional[str] = message.get("storage_uri")
        series_node_id: Optional[str] = message.get("series_node_id")
        instance_node_id: Optional[str] = message.get("instance_node_id")
        frame: int = int(message.get("frame", 1))
        quality: int = int(message.get("quality") or getattr(self.settings, "DICOM_JPEG_QUALITY", 90))
        rows: Optional[int] = message.get("rows")
        columns: Optional[int] = message.get("columns")
        window_center: Optional[float] = message.get("window_center")
        window_width: Optional[float] = message.get("window_width")
        window_shape: Optional[str] = message.get("window_shape")
        test_id: Optional[str] = message.get("test_id")
        acted_by: str = str(message.get("acted_by") or f"actor:transcode_worker_{self.worker_id}")

        transform_key = build_wado_transform_key(
            frame=frame,
            quality=quality,
            rows=rows,
            columns=columns,
            window_center=window_center,
            window_width=window_width,
            window_shape=window_shape,
            media_type="image/jpeg",
        )

        # 1. Check Neo4j :HAS_REPRESENTATION cache first
        if sop_uid:
            cached_rep = graph_service.get_cached_representation_sync(sop_uid, transform_key)
            if cached_rep and cached_rep.get("storage_uri"):
                cached_uri = cached_rep["storage_uri"]
                try:
                    if media_service.exists_sync(cached_uri):
                        jpeg_bytes = media_service.read_sync(cached_uri)
                        return {
                            "success": True,
                            "cached": True,
                            "jpeg_bytes": jpeg_bytes,
                            "storage_uri": cached_uri,
                            "transform_key": transform_key,
                        }
                except Exception as cache_err:
                    logger.warning(
                        "cached_wado_jpeg_read_failed",
                        sop_uid=sop_uid,
                        cached_uri=cached_uri,
                        error=str(cache_err),
                    )

        # 2. Load source DICOM and render JPEG frame
        if not primary_storage_uri:
            return {"success": False, "error": "storage_uri is required for WADO JPEG rendering"}

        try:
            ds = media_service.read_dicom_sync(primary_storage_uri)
            jpeg_bytes = transcode_service.render_wado_jpeg_frame(
                ds,
                frame=frame,
                quality=quality,
                rows=rows,
                columns=columns,
                window_center=window_center,
                window_width=window_width,
                window_shape=window_shape,
            )
        except Exception as render_err:
            logger.error(
                "wado_jpeg_render_failed",
                sop_uid=sop_uid,
                frame=frame,
                error=str(render_err),
                exc_info=True,
            )
            return {"success": False, "error": str(render_err)}

        # 3. Persist rendered JPEG to storage + Neo4j :HAS_REPRESENTATION
        persisted_uri: Optional[str] = None
        if sop_uid:
            try:
                cache_filename = build_wado_cache_filename(sop_uid, transform_key, ext="jpg")
                cache_uri = _derive_cache_uri(primary_storage_uri, "wado", cache_filename)
                persisted_uri = media_service.write_sync(cache_uri, jpeg_bytes, content_type="image/jpeg")

                if not (series_node_id and instance_node_id):
                    inst_info = graph_service.get_instance_with_representations_sync(sop_uid)
                    if inst_info:
                        series_node_id = series_node_id or inst_info.get("series_node_id")
                        instance_node_id = instance_node_id or inst_info.get("instance_node_id")
                        test_id = test_id or inst_info.get("test_id")

                if series_node_id and instance_node_id:
                    rel = HasRepresentationRelation(
                        start_node_id=series_node_id,
                        end_node_id=instance_node_id,
                        representation_kind="WADO_RENDERED",
                        transform_key=transform_key,
                        transfer_syntax_uid=str(JPEGBaseline8Bit),
                        transfer_syntax_name=get_transfer_syntax_name(str(JPEGBaseline8Bit)),
                        media_type="image/jpeg",
                        storage_uri=persisted_uri,
                        file_size_bytes=len(jpeg_bytes),
                        wado_frame=frame,
                        wado_quality=quality,
                        wado_rows=rows,
                        wado_columns=columns,
                        wado_window_center=window_center,
                        wado_window_width=window_width,
                        wado_window_shape=window_shape,
                        test_id=test_id,
                        ActedBy=acted_by,
                    )
                    graph_service.save_representation_sync(rel)
            except Exception as persist_err:
                logger.warning(
                    "wado_cache_persist_failed",
                    sop_uid=sop_uid,
                    transform_key=transform_key,
                    error=str(persist_err),
                )

        return {
            "success": True,
            "cached": False,
            "jpeg_bytes": jpeg_bytes,
            "storage_uri": persisted_uri,
            "transform_key": transform_key,
        }


class DicomTranscodeActor(pykka.ThreadingActor):
    """Coordinator and worker pool for DICOM transcoding and WADO JPEG rendering with request coalescing."""

    use_daemon_thread = True

    def __init__(self, pool_size: Optional[int] = None) -> None:
        super().__init__()
        self.settings = get_settings()
        self.pool_size = pool_size or getattr(self.settings, "DICOM_TRANSCODE_MAX_WORKERS", 4)
        self.workers: List[pykka.ActorRef] = []
        self._worker_index = 0
        self._inflight: Dict[Tuple[str, str], Tuple[pykka.Future[Dict[str, Any]], threading.Event]] = {}

    def on_start(self) -> None:
        for i in range(self.pool_size):
            self.workers.append(DicomTranscodeWorkerActor.start(worker_id=i + 1))
        logger.info("dicom_transcode_actor_started", pool_size=self.pool_size)

    def on_stop(self) -> None:
        for w in self.workers:
            try:
                w.stop()
            except Exception:
                pass
        self.workers.clear()
        self._inflight.clear()
        logger.info("dicom_transcode_actor_stopped")

    @staticmethod
    def _coalesce_key(message: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        sop_uid = str(message.get("sop_instance_uid") or "")
        if not sop_uid:
            return None
        msg_type = str(message.get("type", "")).upper()
        if msg_type == "GET_OR_TRANSCODE_DICOM":
            ts_uid = str(message.get("target_transfer_syntax_uid") or "")
            return (sop_uid, build_dicom_transform_key(ts_uid)) if ts_uid else None
        if msg_type == "GET_OR_RENDER_WADO_JPEG":
            tkey = build_wado_transform_key(
                frame=int(message.get("frame", 1)),
                quality=int(message.get("quality") or 90),
                rows=message.get("rows"),
                columns=message.get("columns"),
                window_center=message.get("window_center"),
                window_width=message.get("window_width"),
                window_shape=message.get("window_shape"),
            )
            return (sop_uid, tkey)
        return None

    def _submit_async(self, payload: Dict[str, Any]) -> pykka.Future[Dict[str, Any]]:
        """Dispatch work to a worker pool member without blocking the coordinator, coalescing duplicates."""
        if not self.workers:
            err_fut: pykka.Future[Dict[str, Any]] = pykka.ThreadingFuture()
            err_fut.set({"success": False, "error": "No available transcode workers"})
            return err_fut

        key = self._coalesce_key(payload)
        if key is not None and key in self._inflight:
            existing_fut, existing_done = self._inflight[key]
            if not existing_done.is_set():
                return existing_fut
            self._inflight.pop(key, None)

        done_event = threading.Event()
        worker_payload = dict(payload)
        worker_payload["_done_event"] = done_event

        worker = self.workers[self._worker_index % len(self.workers)]
        self._worker_index += 1
        fut: pykka.Future[Dict[str, Any]] = worker.ask(worker_payload, block=False)

        if key is not None:
            self._inflight[key] = (fut, done_event)

            # Schedule cleanup when worker future completes via lightweight daemon waiter
            def _await_and_clear() -> None:
                try:
                    fut.get(timeout=float(getattr(self.settings, "DICOM_TRANSCODE_TIMEOUT_SEC", 60.0)) + 5.0)
                except Exception:
                    pass
                finally:
                    done_event.set()
                    try:
                        if self.actor_ref.is_alive():
                            self.actor_ref.tell({"type": "CLEAR_INFLIGHT", "key": key, "fut": fut})
                    except Exception:
                        pass

            threading.Thread(target=_await_and_clear, daemon=True).start()

        return fut

    def on_receive(self, message: Dict[str, Any]) -> Any:
        msg_type = str(message.get("type", "")).upper()
        if msg_type == "PING":
            return {
                "status": "PONG",
                "pool_size": len(self.workers),
                "workers": [w.is_alive() for w in self.workers],
            }

        if msg_type == "CLEAR_INFLIGHT":
            key = message.get("key")
            fut = message.get("fut")
            if key is not None and key in self._inflight:
                existing_fut, _ = self._inflight[key]
                if fut is None or existing_fut is fut:
                    self._inflight.pop(key, None)
            return None

        if msg_type == "SUBMIT":
            payload = message.get("payload") or {}
            return self._submit_async(payload)

        if msg_type in ("GET_OR_TRANSCODE_DICOM", "GET_OR_RENDER_WADO_JPEG"):
            timeout = float(message.get("timeout") or getattr(self.settings, "DICOM_TRANSCODE_TIMEOUT_SEC", 60.0))
            fut = self._submit_async(message)
            return fut.get(timeout=timeout)

        return {"success": False, "error": f"Unknown message type: {msg_type}"}


_transcode_actor_ref: Optional[pykka.ActorRef] = None
_transcode_actor_lock = threading.Lock()


def get_transcode_actor() -> pykka.ActorRef:
    """Get or start the singleton DicomTranscodeActor coordinator."""
    global _transcode_actor_ref
    with _transcode_actor_lock:
        if _transcode_actor_ref is None or not _transcode_actor_ref.is_alive():
            _transcode_actor_ref = DicomTranscodeActor.start()
        return _transcode_actor_ref


def request_transcode_dicom(message: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
    """Submit a non-blocking, coalesced DICOM transcode request to the worker pool and await the result."""
    actor = get_transcode_actor()
    eff_timeout = float(timeout or getattr(get_settings(), "DICOM_TRANSCODE_TIMEOUT_SEC", 60.0))
    payload = dict(message)
    payload["type"] = "GET_OR_TRANSCODE_DICOM"
    fut: pykka.Future[Dict[str, Any]] = actor.ask({"type": "SUBMIT", "payload": payload}, timeout=eff_timeout)
    return fut.get(timeout=eff_timeout)


def request_render_wado_jpeg(message: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
    """Submit a non-blocking, coalesced WADO JPEG render request to the worker pool and await the result."""
    actor = get_transcode_actor()
    eff_timeout = float(timeout or getattr(get_settings(), "DICOM_TRANSCODE_TIMEOUT_SEC", 60.0))
    payload = dict(message)
    payload["type"] = "GET_OR_RENDER_WADO_JPEG"
    fut: pykka.Future[Dict[str, Any]] = actor.ask({"type": "SUBMIT", "payload": payload}, timeout=eff_timeout)
    return fut.get(timeout=eff_timeout)


def stop_transcode_actor() -> None:
    """Stop the singleton DicomTranscodeActor and its worker pool."""
    global _transcode_actor_ref
    with _transcode_actor_lock:
        if _transcode_actor_ref is not None:
            try:
                _transcode_actor_ref.stop()
            except Exception:
                pass
            _transcode_actor_ref = None
