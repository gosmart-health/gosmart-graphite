"""Modular unit tests for QueryExpansionService."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gosmart_graphite.core.config import Settings
from gosmart_graphite.model.llm_config import LLM_Config
from gosmart_graphite.service.query_expansion_service import (
    DEFAULT_MAX_ALTERNATES,
    DEFAULT_QUERY_EXPANSION_TAG,
    QueryExpansionOutput,
    QueryExpansionService,
    _extract_alternates_from_response,
    _sanitize_alternates,
)


def _sample_llm_cfg(**overrides: object) -> LLM_Config:
    data: dict[str, object] = {
        "tag": DEFAULT_QUERY_EXPANSION_TAG,
        "provider": "googleai",
        "model": "gemini-2.5-flash",
        "api_key": "fake-key",
    }
    data.update(overrides)
    return LLM_Config(**data)  # type: ignore[arg-type]


def test_extract_alternates_from_response_variants() -> None:
    assert _extract_alternates_from_response(
        SimpleNamespace(output=QueryExpansionOutput(alternates=["PE", "pulmonary thromboembolism"]), text="")
    ) == ["PE", "pulmonary thromboembolism"]

    assert _extract_alternates_from_response(
        SimpleNamespace(output={"alternates": ["pleural fluid", "effusion"]}, text="")
    ) == ["pleural fluid", "effusion"]

    assert _extract_alternates_from_response(
        SimpleNamespace(output=None, text='```json\n{"alternates": ["consolidation", "infiltrate"]}\n```')
    ) == ["consolidation", "infiltrate"]

    assert _extract_alternates_from_response(SimpleNamespace(output=None, text='["fracture", "os odontoideum"]')) == [
        "fracture",
        "os odontoideum",
    ]

    assert _extract_alternates_from_response(SimpleNamespace(output=None, text="not json at all")) == []


def test_sanitize_alternates_deduplicates_and_caps() -> None:
    raw = [
        "  pulmonary embolism ",
        "PE",
        "pe",
        "   ",
        "pulmonary thromboembolism",
        "lung clot",
        "VTE",
    ]
    assert _sanitize_alternates("Pulmonary Embolism", raw, max_alternates=3) == [
        "PE",
        "pulmonary thromboembolism",
        "lung clot",
    ]
    assert _sanitize_alternates("pneumonia", raw, max_alternates=0) == []


@pytest.mark.anyio
async def test_expand_query_async_structured_output_and_config_lookup() -> None:
    cfg = _sample_llm_cfg()
    mock_llm_svc = MagicMock()
    mock_llm_svc.resolve_config_for_group = AsyncMock(return_value=cfg)

    mock_ai = MagicMock()
    mock_ai.generate = AsyncMock(
        return_value=SimpleNamespace(
            output=QueryExpansionOutput(
                alternates=["pulmonary embolism", "PE", "pulmonary thromboembolism", "lung clot", "extra"]
            ),
            text="",
        )
    )

    svc = QueryExpansionService(llm_config_service=mock_llm_svc, ai=mock_ai, settings=Settings(_env_file=None))
    result = await svc.expand_query_async("pulmonary embolism", group_id="grp-1", test_id="t_qe")

    assert result == ["PE", "pulmonary thromboembolism", "lung clot"]
    assert len(result) == DEFAULT_MAX_ALTERNATES
    mock_llm_svc.resolve_config_for_group.assert_awaited_once_with(
        tag=DEFAULT_QUERY_EXPANSION_TAG,
        group_id="grp-1",
        test_id="t_qe",
    )
    mock_ai.generate.assert_awaited_once()
    assert mock_ai.generate.call_args.kwargs["model"] == "googleai/gemini-2.5-flash"
    assert mock_ai.generate.call_args.kwargs["output_schema"] is QueryExpansionOutput


@pytest.mark.anyio
async def test_expand_query_async_unconfigured_logs_warning_and_returns_empty() -> None:
    mock_llm_svc = MagicMock()
    mock_llm_svc.resolve_config_for_group = AsyncMock(return_value=None)
    svc = QueryExpansionService(llm_config_service=mock_llm_svc, settings=Settings(_env_file=None))

    with patch("gosmart_graphite.service.query_expansion_service.logger") as mock_logger:
        res = await svc.expand_query_async("pneumonia", group_id="grp-1")

    assert res == []
    mock_logger.warning.assert_called_once()
    assert mock_logger.warning.call_args.args[0] == "query_expansion_llm_not_configured"


@pytest.mark.anyio
async def test_expand_query_async_provider_error_and_timeout_fallback_with_warning() -> None:
    cfg = _sample_llm_cfg(extra_config={"timeout": 1.0})
    mock_ai_err = MagicMock()
    mock_ai_err.generate = AsyncMock(side_effect=RuntimeError("provider 503"))
    svc_err = QueryExpansionService(config=cfg, ai=mock_ai_err, settings=Settings(_env_file=None))

    with patch("gosmart_graphite.service.query_expansion_service.logger") as mock_logger:
        res_err = await svc_err.expand_query_async("cardiomegaly")
    assert res_err == []
    mock_logger.warning.assert_called_once()
    assert mock_logger.warning.call_args.args[0] == "query_expansion_failed_fallback"

    mock_ai_timeout = MagicMock()
    mock_ai_timeout.generate = AsyncMock(side_effect=TimeoutError("timed out"))
    svc_to = QueryExpansionService(config=cfg, ai=mock_ai_timeout, settings=Settings(_env_file=None))

    with patch("gosmart_graphite.service.query_expansion_service.logger") as mock_logger:
        res_to = await svc_to.expand_query_async("cardiomegaly")
    assert res_to == []
    mock_logger.warning.assert_called_once()
    assert mock_logger.warning.call_args.args[0] == "query_expansion_timeout_fallback"


def test_expand_query_sync_wrapper() -> None:
    cfg = _sample_llm_cfg()
    mock_ai = MagicMock()
    mock_ai.generate = AsyncMock(
        return_value=SimpleNamespace(output=None, text='{"alternates": ["effusion", "pleural fluid"]}')
    )
    svc = QueryExpansionService(config=cfg, ai=mock_ai, settings=Settings(_env_file=None))
    assert svc.expand_query("pleural effusion") == ["effusion", "pleural fluid"]
    assert svc.expand_query("   ") == []
