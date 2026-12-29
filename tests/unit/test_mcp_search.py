"""Modular unit tests for the search_reports MCP tool."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.model.search import SearchResult
from gosmart_graphite.service.embedding_service import DEFAULT_EMBEDDING_TAG
from gosmart_graphite.service.mcp_service import (
    _current_mcp_group,
    _current_mcp_user,
    search_reports,
)
from gosmart_graphite.service.query_expansion_service import DEFAULT_MAX_ALTERNATES, DEFAULT_QUERY_EXPANSION_TAG


def _sample_result() -> SearchResult:
    return SearchResult(
        score=0.95,
        lucene_score=2.4,
        matched_query="PE",
        node_label="DiagnosticReport",
        node_id="dr-node-1",
        text="Segmental pulmonary thromboembolism.",
        target_field_tag="CONCLUSION",
        model_tag=DEFAULT_EMBEDDING_TAG,
        document_id="doc-1",
        is_deleted=False,
    )


@pytest.mark.anyio
async def test_search_reports_delegates_with_rebac_group_and_audits() -> None:
    user_token = _current_mcp_user.set({"id": "u-1", "primary_email": "rad@example.com", "system_roles": ["USER"]})
    grp_token = _current_mcp_group.set("grp-active")
    try:
        with (
            patch(
                "gosmart_graphite.service.mcp_service._resolve_mcp_accessible_group_ids",
                new=AsyncMock(return_value=["grp-active", "grp-child"]),
            ),
            patch(
                "gosmart_graphite.service.mcp_service.search_service.search_async",
                new=AsyncMock(return_value=[_sample_result()]),
            ) as mock_search,
            patch("gosmart_graphite.service.mcp_service.record_audit") as mock_audit,
        ):
            payload = await search_reports(
                query="lung clot",
                limit=5,
                min_score=0.5,
                include=["Encounter"],
                target_field_tags=["CONCLUSION"],
                test_id="t_mcp_srch",
            )
    finally:
        _current_mcp_user.reset(user_token)
        _current_mcp_group.reset(grp_token)

    assert payload["query"] == "lung clot"
    assert payload["count"] == 1
    hit = payload["results"][0]
    assert hit["node_id"] == "dr-node-1"
    assert hit["document_id"] == "doc-1"
    assert hit["score"] == pytest.approx(0.95)
    assert hit["lucene_score"] == pytest.approx(2.4)
    assert hit["matched_query"] == "PE"
    assert "encounter" not in hit  # exclude_none=True keeps payload compact

    mock_search.assert_awaited_once_with(
        "lung clot",
        group_id="grp-active",
        accessible_group_ids=["grp-active", "grp-child"],
        limit=5,
        min_score=0.5,
        tag=DEFAULT_EMBEDDING_TAG,
        expansion_tag=DEFAULT_QUERY_EXPANSION_TAG,
        max_alternates=DEFAULT_MAX_ALTERNATES,
        include=["Encounter"],
        target_labels=None,
        target_field_tags=["CONCLUSION"],
        include_deleted=False,
        test_id="t_mcp_srch",
    )
    mock_audit.assert_called_once()
    assert mock_audit.call_args.kwargs["action"] == AuditAction.REPORTS_SEARCHED
    assert mock_audit.call_args.kwargs["status_code"] == 200
    assert mock_audit.call_args.kwargs["actor_id"] == "user:rad@example.com"


@pytest.mark.anyio
async def test_search_reports_include_deleted_requires_admin() -> None:
    user_token = _current_mcp_user.set({"id": "u-2", "primary_email": "viewer@example.com", "system_roles": ["USER"]})
    try:
        with (
            patch(
                "gosmart_graphite.service.mcp_service.search_service.search_async",
                new=AsyncMock(),
            ) as mock_search,
            patch("gosmart_graphite.service.mcp_service.record_audit") as mock_audit,
        ):
            with pytest.raises(ToolError, match="Permission denied"):
                await search_reports(query="pneumonia", include_deleted=True)
    finally:
        _current_mcp_user.reset(user_token)

    mock_search.assert_not_awaited()
    mock_audit.assert_called_once()
    assert mock_audit.call_args.kwargs["status_code"] == 403
    assert mock_audit.call_args.kwargs["action"] == AuditAction.REPORTS_SEARCHED

    # Admin succeeds with include_deleted=True
    admin_token = _current_mcp_user.set(
        {"id": "u-adm", "primary_email": "admin@example.com", "system_roles": ["PLATFORM_ADMIN"]}
    )
    try:
        with (
            patch(
                "gosmart_graphite.service.mcp_service._resolve_mcp_accessible_group_ids",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "gosmart_graphite.service.mcp_service.search_service.search_async",
                new=AsyncMock(return_value=[]),
            ) as mock_search_admin,
            patch("gosmart_graphite.service.mcp_service.record_audit") as mock_audit_admin,
        ):
            resp = await search_reports(query="pneumonia", include_deleted=True)
    finally:
        _current_mcp_user.reset(admin_token)

    assert resp == {"query": "pneumonia", "count": 0, "results": []}
    assert mock_search_admin.call_args.kwargs["include_deleted"] is True
    assert mock_audit_admin.call_args.kwargs["status_code"] == 200


@pytest.mark.anyio
async def test_search_reports_wraps_validation_and_runtime_errors_as_tool_error() -> None:
    with (
        patch(
            "gosmart_graphite.service.mcp_service._resolve_mcp_accessible_group_ids",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "gosmart_graphite.service.mcp_service.search_service.search_async",
            new=AsyncMock(side_effect=ValueError("LLM configuration for tag 'embedding-v1' is not configured.")),
        ),
    ):
        with pytest.raises(ToolError, match="not configured"):
            await search_reports(query="pneumonia")


@pytest.mark.anyio
async def test_search_reports_registered_on_mcp_server() -> None:
    from gosmart_graphite.service.mcp_service import mcp

    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert "search_reports" in names
