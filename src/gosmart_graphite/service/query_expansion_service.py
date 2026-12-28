"""LLM-powered clinical search query expansion using group-scoped LLM_Config + Genkit."""

from __future__ import annotations

import asyncio
import json
import re
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Optional

from genkit import Genkit
from pydantic import BaseModel, Field

from gosmart_graphite.core.config import Settings, get_settings
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.model.llm_config import LLM_Config
from gosmart_graphite.service.genkit_client import (
    GenkitClientCache,
    resolve_genkit_model_name,
    resolve_genkit_provider,
)

if TYPE_CHECKING:
    from gosmart_graphite.service.llm_config_service import LLMConfigService

logger = get_logger("gosmart_gs.query_expansion_service")

DEFAULT_QUERY_EXPANSION_TAG: str = "query-expansion"
DEFAULT_MAX_ALTERNATES: int = 3
DEFAULT_EXPANSION_TIMEOUT_SEC: float = 15.0

_SYSTEM_PROMPT = (
    "You are a clinical radiology search assistant. Given a user search query, generate concise "
    "alternate clinical/radiology phrases, abbreviations, or synonyms suitable for full-text search "
    "against diagnostic imaging reports (findings and conclusions). "
    'Respond strictly with JSON matching the schema: {"alternates": ["phrase 1", ...]}. '
    "Do not repeat the original query, do not add explanations, and keep each phrase short."
)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class QueryExpansionOutput(BaseModel):
    """Structured LLM output schema containing alternate clinical search phrases."""

    alternates: list[str] = Field(
        default_factory=list,
        description="Concise clinical/radiology synonym or alternate search phrases",
    )


def _extract_alternates_from_response(response: Any) -> list[str]:
    """Parse alternate phrase strings from a Genkit ModelResponse (output schema or JSON text fallback)."""
    output = getattr(response, "output", None)
    if isinstance(output, QueryExpansionOutput):
        return list(output.alternates)
    if isinstance(output, dict) and isinstance(output.get("alternates"), list):
        return [str(x) for x in output["alternates"] if x is not None]
    if isinstance(output, list):
        return [str(x) for x in output if x is not None]

    raw_text = getattr(response, "text", None)
    if not isinstance(raw_text, str) or not raw_text.strip():
        return []

    cleaned = _CODE_FENCE_RE.sub("", raw_text.strip()).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        # Attempt to locate the first JSON object or array within surrounding text.
        obj_match = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", cleaned)
        if not obj_match:
            return []
        try:
            parsed = json.loads(obj_match.group(1))
        except json.JSONDecodeError:
            return []

    if isinstance(parsed, dict) and isinstance(parsed.get("alternates"), list):
        return [str(x) for x in parsed["alternates"] if x is not None]
    if isinstance(parsed, list):
        return [str(x) for x in parsed if x is not None]
    return []


def _sanitize_alternates(
    original_query: str,
    candidates: list[str],
    *,
    max_alternates: int,
) -> list[str]:
    """Strip, deduplicate (case-insensitive), exclude the original query, and cap at max_alternates."""
    if max_alternates <= 0:
        return []
    seen = {original_query.strip().lower()}
    result: list[str] = []
    for item in candidates:
        if not isinstance(item, str):
            continue
        phrase = item.strip()
        if not phrase:
            continue
        key = phrase.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(phrase)
        if len(result) >= max_alternates:
            break
    return result


class QueryExpansionService:
    """Synthesizes alternate clinical search phrases via a group-scoped LLM_Config + Genkit."""

    def __init__(
        self,
        config: Optional[LLM_Config] = None,
        llm_config_service: Optional[LLMConfigService] = None,
        ai: Optional[Genkit] = None,
        settings: Optional[Settings] = None,
    ) -> None:
        self._static_config: Optional[LLM_Config] = config
        self._llm_config_service: Optional[LLMConfigService] = llm_config_service
        self._ai: Optional[Genkit] = ai
        self.settings: Settings = settings or get_settings()
        self._genkit_cache = GenkitClientCache()

    def _get_llm_config_service(self) -> LLMConfigService:
        if self._llm_config_service is not None:
            return self._llm_config_service
        from gosmart_graphite.service.llm_config_service import llm_config_service as default_llm_config_service

        return default_llm_config_service

    def _encryption_key(self) -> Optional[str]:
        if self.settings.LLM_CONFIG_ENCRYPTION_KEY is not None:
            val = self.settings.LLM_CONFIG_ENCRYPTION_KEY.get_secret_value().strip()
            return val if val else None
        return None

    def _resolve_api_key(self, cfg: LLM_Config) -> str:
        return cfg.resolve_api_key(encryption_key=self._encryption_key())

    def _is_config_usable(self, cfg: Optional[LLM_Config]) -> bool:
        if cfg is None:
            return False
        if not (cfg.model or "").strip():
            return False
        provider = resolve_genkit_provider(
            cfg,
            resolved_api_key="",
            fallback_project_id=self.settings.GOOGLE_CLOUD_PROJECT,
        )
        if provider == "ollama":
            return bool((cfg.url or "").strip())
        if provider in ("vertexai", "googleai"):
            return True
        return False

    def _get_or_create_genkit(
        self,
        cfg: LLM_Config,
        *,
        provider: str,
        api_key: str,
    ) -> Genkit:
        if self._ai is not None:
            return self._ai
        return self._genkit_cache.get_or_create(
            cfg,
            provider=provider,
            api_key=api_key,
            fallback_project_id=self.settings.GOOGLE_CLOUD_PROJECT,
        )

    async def _resolve_runtime_config(
        self,
        *,
        tag: str,
        group_id: Optional[str],
        test_id: Optional[str],
        llm_config: Optional[LLM_Config],
    ) -> Optional[LLM_Config]:
        cfg = llm_config or self._static_config
        if cfg is not None:
            return cfg
        return await self._get_llm_config_service().resolve_config_for_group(
            tag=tag,
            group_id=group_id,
            test_id=test_id,
        )

    async def expand_query_async(
        self,
        query: str,
        *,
        group_id: Optional[str] = None,
        tag: str = DEFAULT_QUERY_EXPANSION_TAG,
        max_alternates: int = DEFAULT_MAX_ALTERNATES,
        test_id: Optional[str] = None,
        llm_config: Optional[LLM_Config] = None,
    ) -> list[str]:
        """Generate up to ``max_alternates`` alternate clinical search phrases.

        On unconfigured LLM, timeout, or provider/parse errors, logs a WARNING and
        returns ``[]`` so callers gracefully fall back to the original query only.
        """
        clean_query = query.strip() if isinstance(query, str) else ""
        if not clean_query or max_alternates <= 0:
            return []

        try:
            cfg = await self._resolve_runtime_config(
                tag=tag,
                group_id=group_id,
                test_id=test_id,
                llm_config=llm_config,
            )
        except Exception as exc:
            logger.warning(
                "query_expansion_config_lookup_failed",
                tag=tag,
                group_id=group_id,
                test_id=test_id,
                error=str(exc),
            )
            return []

        if not self._is_config_usable(cfg) or cfg is None:
            logger.warning(
                "query_expansion_llm_not_configured",
                tag=tag,
                group_id=group_id,
                test_id=test_id,
            )
            return []

        try:
            resolved_key = self._resolve_api_key(cfg)
            provider = resolve_genkit_provider(
                cfg,
                resolved_api_key=resolved_key,
                fallback_project_id=self.settings.GOOGLE_CLOUD_PROJECT,
            )
            model_name = resolve_genkit_model_name(
                cfg,
                resolved_api_key=resolved_key,
                fallback_project_id=self.settings.GOOGLE_CLOUD_PROJECT,
            )

            gen_config: dict[str, Any] = dict(cfg.extra_config) if cfg.extra_config else {}
            timeout_sec = float(gen_config.pop("timeout", DEFAULT_EXPANSION_TIMEOUT_SEC))
            if timeout_sec <= 0:
                timeout_sec = DEFAULT_EXPANSION_TIMEOUT_SEC

            ai_client = self._get_or_create_genkit(cfg, provider=provider, api_key=resolved_key)
            prompt = (
                f"Generate up to {max_alternates} concise alternate clinical search phrases "
                f"for the following query:\n\n{clean_query}"
            )
            response = await asyncio.wait_for(
                ai_client.generate(
                    model=model_name,
                    system=_SYSTEM_PROMPT,
                    prompt=prompt,
                    output_schema=QueryExpansionOutput,
                    config=gen_config if gen_config else None,
                ),
                timeout=timeout_sec,
            )
            raw_alternates = _extract_alternates_from_response(response)
            alternates = _sanitize_alternates(
                clean_query,
                raw_alternates,
                max_alternates=max_alternates,
            )
            logger.info(
                "query_expansion_completed",
                tag=tag,
                model=model_name,
                group_id=group_id,
                query=clean_query,
                alternates=alternates,
            )
            return alternates
        except TimeoutError:
            logger.warning(
                "query_expansion_timeout_fallback",
                tag=tag,
                group_id=group_id,
                test_id=test_id,
                query=clean_query,
            )
            return []
        except Exception as exc:
            logger.warning(
                "query_expansion_failed_fallback",
                tag=tag,
                group_id=group_id,
                test_id=test_id,
                query=clean_query,
                error=str(exc),
            )
            return []

    def expand_query(
        self,
        query: str,
        *,
        group_id: Optional[str] = None,
        tag: str = DEFAULT_QUERY_EXPANSION_TAG,
        max_alternates: int = DEFAULT_MAX_ALTERNATES,
        test_id: Optional[str] = None,
        llm_config: Optional[LLM_Config] = None,
    ) -> list[str]:
        """Synchronously expand a query into alternate phrases (safe inside/outside active event loops)."""
        coro = self.expand_query_async(
            query,
            group_id=group_id,
            tag=tag,
            max_alternates=max_alternates,
            test_id=test_id,
            llm_config=llm_config,
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(asyncio.run, coro)
                return future.result()

        return asyncio.run(coro)


query_expansion_service = QueryExpansionService()

__all__ = [
    "DEFAULT_EXPANSION_TIMEOUT_SEC",
    "DEFAULT_MAX_ALTERNATES",
    "DEFAULT_QUERY_EXPANSION_TAG",
    "QueryExpansionOutput",
    "QueryExpansionService",
    "query_expansion_service",
]
