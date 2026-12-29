"""Shared Genkit provider resolution, client creation, and thread-safe client caching."""

from __future__ import annotations

import threading
from typing import Any, Optional

from genkit import Genkit
from genkit_google_genai import GoogleAI, VertexAI
from genkit_ollama import Ollama

from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.model.llm_config import LLM_Config

logger = get_logger("gosmart_gs.genkit_client")

_KNOWN_PROVIDER_PREFIXES: tuple[str, ...] = ("ollama/", "googleai/", "vertexai/")


def resolve_genkit_provider(
    cfg: Optional[LLM_Config],
    *,
    model: Optional[str] = None,
    resolved_api_key: str = "",
    fallback_project_id: Optional[str] = None,
) -> str:
    """Determine the active Genkit provider ('ollama', 'googleai', or 'vertexai')."""
    target_model = (model or (cfg.model if cfg else "") or "").strip()
    provider = (cfg.provider if cfg else "").strip().lower()
    project_id = (cfg.project_id if cfg else None) or fallback_project_id

    if target_model.startswith("ollama/"):
        return "ollama"
    if target_model.startswith("googleai/"):
        return "googleai"
    if target_model.startswith("vertexai/"):
        if resolved_api_key and not project_id:
            return "googleai"
        return "vertexai"

    if provider == "ollama":
        return "ollama"
    if provider in ("googleai", "google_ai", "gemini"):
        return "googleai"
    if provider in ("vertexai", "vertex", "vertex_ai", "google", "google_vertex"):
        if resolved_api_key and not project_id:
            return "googleai"
        return "vertexai"

    if cfg and (cfg.url or "").strip():
        return "ollama"

    return provider


def resolve_genkit_model_name(
    cfg: Optional[LLM_Config],
    *,
    model: Optional[str] = None,
    resolved_api_key: str = "",
    fallback_project_id: Optional[str] = None,
) -> str:
    """Return the fully-qualified Genkit identifier (e.g. 'googleai/gemini-2.5-flash')."""
    raw_model = (model or (cfg.model if cfg else "") or "").strip()
    if not raw_model:
        raise ValueError("LLM_Config model is not configured.")

    provider = resolve_genkit_provider(
        cfg,
        model=raw_model,
        resolved_api_key=resolved_api_key,
        fallback_project_id=fallback_project_id,
    )

    target_model = raw_model
    for prefix in _KNOWN_PROVIDER_PREFIXES:
        if target_model.startswith(prefix):
            target_model = target_model[len(prefix) :]
            break

    if provider in ("ollama", "googleai", "vertexai"):
        return f"{provider}/{target_model}"

    raw_provider = cfg.provider if cfg else ""
    raise ValueError(
        f"Unsupported or missing LLM provider '{raw_provider}'. Expected 'ollama', 'googleai', or 'vertexai'."
    )


def create_genkit_client(
    cfg: LLM_Config,
    *,
    provider: str,
    api_key: str,
    fallback_project_id: Optional[str] = None,
) -> Genkit:
    """Instantiate a Genkit client with the Ollama, GoogleAI, or VertexAI plugin."""
    if provider == "ollama":
        base_url = (cfg.url or "").strip() or None
        logger.debug("initializing_genkit_ollama", base_url=base_url, tag=cfg.tag)
        return Genkit(plugins=[Ollama(base_url=base_url)])

    effective_key = api_key.strip() or None

    if provider == "googleai":
        logger.debug("initializing_genkit_googleai", has_api_key=bool(effective_key), tag=cfg.tag)
        return Genkit(plugins=[GoogleAI(api_key=effective_key)])

    if provider == "vertexai":
        project = cfg.project_id or fallback_project_id
        location = (cfg.location or "us-central1").strip()
        logger.debug(
            "initializing_genkit_vertexai",
            project=project,
            location=location,
            has_api_key=bool(effective_key),
            tag=cfg.tag,
        )
        return Genkit(plugins=[VertexAI(project=project, location=location, api_key=effective_key)])

    raise ValueError(
        f"Unsupported or missing LLM provider '{cfg.provider}'. Expected 'ollama', 'googleai', or 'vertexai'."
    )


class GenkitClientCache:
    """Thread-safe cache of Genkit clients keyed by (provider, client_fingerprint)."""

    def __init__(self) -> None:
        self._cache: dict[tuple[Any, ...], Genkit] = {}
        self._lock = threading.Lock()

    def get_or_create(
        self,
        cfg: LLM_Config,
        *,
        provider: str,
        api_key: str,
        fallback_project_id: Optional[str] = None,
    ) -> Genkit:
        fingerprint = (
            provider,
            cfg.client_fingerprint(
                resolved_api_key=api_key,
                fallback_project_id=fallback_project_id,
            ),
        )
        with self._lock:
            cached = self._cache.get(fingerprint)
            if cached is not None:
                return cached
            client = create_genkit_client(
                cfg,
                provider=provider,
                api_key=api_key,
                fallback_project_id=fallback_project_id,
            )
            self._cache[fingerprint] = client
            return client

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
