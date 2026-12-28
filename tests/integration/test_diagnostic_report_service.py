"""Integration tests for DiagnosticReportService and TextIndexActor against Neo4j Lucene FULLTEXT index."""

import base64

import pytest
from fhir.resources.R4B.diagnosticreport import DiagnosticReport
from fhir.resources.R4B.encounter import Encounter

from gosmart_graphite.actor.text_index_actor import TextIndexActor
from gosmart_graphite.db.neo4j import neo4j_client
from gosmart_graphite.model.actor_message import TextIndexMessage, TextIndexMethod
from gosmart_graphite.model.auth import Group, GroupNode
from gosmart_graphite.model.result import STATUS_OK
from gosmart_graphite.model.search_document import (
    SEARCH_TEXT_FULLTEXT_INDEX_NAME,
    DiagnosticReportFieldTag,
)
from gosmart_graphite.service.diagnostic_report_service import DiagnosticReportService, ReportTexts
from gosmart_graphite.service.fhir_service import EncRelevantResources, FhirService
from gosmart_graphite.service.graph_service import GraphService


@pytest.mark.anyio
async def test_ensure_group_context_resolves_group_from_neo4j():
    """Verify ensure_group_context resolves Group via DiagnosticReport->Encounter->Group without LLM_Config."""
    if not await neo4j_client.verify_connectivity():
        pytest.skip(f"Neo4j database is not reachable at {neo4j_client.settings.DB_CONNECTION_URI}")

    test_id = "test_diagnostic_report_group_context"
    fhir_svc = FhirService()
    dr_svc = DiagnosticReportService()

    # Clean up prior test-generated data BEFORE the test (retain after test for inspection)
    await fhir_svc.cleanup_upserted_resources(test_id=test_id)

    grp = GroupNode(
        name="DR Group Context Clinic",
        code="DR_GRP_CTX_CLINIC",
        group_type="FACILITY",
        is_active=True,
        test_id=test_id,
        ActedBy="pytest",
    )
    await neo4j_client.execute_query(
        """
        MERGE (g:Group {id: $id})
        SET g.name = $name,
            g.code = $code,
            g.group_type = $group_type,
            g.is_active = true,
            g.test_id = $test_id,
            g.Action = 'CREATE',
            g.ActedAt = datetime({timezone: 'UTC'}),
            g.ActedBy = 'pytest',
            g.CreatedAt = datetime({timezone: 'UTC'})
        """,
        {
            "id": grp.id,
            "name": grp.name,
            "code": grp.code,
            "group_type": grp.group_type,
            "test_id": test_id,
        },
    )

    enc_r4b = Encounter.model_validate(
        {
            "resourceType": "Encounter",
            "id": "enc-dr-grp-1",
            "status": "finished",
            "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
        }
    )
    dr_r4b = DiagnosticReport.model_validate(
        {
            "resourceType": "DiagnosticReport",
            "id": "dr-grp-1",
            "status": "final",
            "code": {"text": "CT CHEST"},
            "encounter": {"reference": "Encounter/enc-dr-grp-1"},
            "conclusion": "Normal chest CT.",
        }
    )

    upsert_res = await fhir_svc.upsert_relevant_resources(
        EncRelevantResources(encounter=enc_r4b, diagnostic_reports=[dr_r4b]),
        test_id=test_id,
        acted_by="pytest",
    )
    enc_node_id = next(n["id"] for n in upsert_res["nodes"] if n["label"] == "Encounter")
    link_res = await fhir_svc.link_encounter_to_group(
        encounter_id=enc_node_id,
        group_id=grp.id,
        test_id=test_id,
        acted_by="pytest",
    )
    assert link_res["linked"] is True

    # 1. Resolve via persisted DiagnosticReport node -> Encounter -> Group
    rt_primary = ReportTexts(report=dr_r4b)
    res_primary = dr_svc.ensure_group_context(rt_primary, test_id=test_id)
    assert res_primary.status == STATUS_OK
    assert rt_primary.group_context is not None
    assert rt_primary.group_context.id == grp.id

    # 2. Unpersisted DiagnosticReport falls back to referenced Encounter node -> Group
    report_via_enc = DiagnosticReport(
        id="dr-grp-unpersisted",
        status="final",
        code={"text": "CT CHEST"},
        encounter={"reference": "Encounter/enc-dr-grp-1"},
    )
    rt_fallback_enc = ReportTexts(report=report_via_enc)
    res_enc = dr_svc.ensure_group_context(rt_fallback_enc, test_id=test_id)
    assert res_enc.status == STATUS_OK
    assert rt_fallback_enc.group_context is not None
    assert rt_fallback_enc.group_context.id == grp.id

    # 3. Orphan report falls back to LostAndFound
    orphan_report = DiagnosticReport(id="dr-grp-orphan", status="final", code={"text": "CT CHEST"})
    rt_orphan = ReportTexts(report=orphan_report)
    res_orphan = dr_svc.ensure_group_context(rt_orphan, test_id=test_id)
    assert res_orphan.status == STATUS_OK
    assert rt_orphan.group_context is not None
    assert rt_orphan.group_context.code == "LOST_AND_FOUND"


@pytest.mark.anyio
async def test_search_schema_and_register_report_texts_idempotency_and_fulltext_query():
    """Verify search_schema.cypher applies cleanly and register_report_texts is searchable via Lucene."""
    if not await neo4j_client.verify_connectivity():
        pytest.skip(f"Neo4j database is not reachable at {neo4j_client.settings.DB_CONNECTION_URI}")

    graph_svc = GraphService()
    await graph_svc.init_schema_constraints(force=True)

    idx_rows = await neo4j_client.execute_query(
        """
        SHOW FULLTEXT INDEXES
        YIELD name, labelsOrTypes, properties, state, options
        WHERE name = $index_name
        RETURN name, labelsOrTypes, properties, state, options
        """,
        {"index_name": SEARCH_TEXT_FULLTEXT_INDEX_NAME},
    )
    assert len(idx_rows) == 1
    assert idx_rows[0]["labelsOrTypes"] == ["SearchDocument"]
    assert idx_rows[0]["properties"] == ["text"]
    assert idx_rows[0]["state"] == "ONLINE"

    test_id = "test_diagnostic_report_register_texts"
    fhir_svc = FhirService()
    dr_svc = DiagnosticReportService()

    await fhir_svc.cleanup_upserted_resources(test_id=test_id)

    grp = GroupNode(
        name="DR Register Clinic",
        code="DR_REG_CLINIC",
        group_type="FACILITY",
        is_active=True,
        test_id=test_id,
        ActedBy="pytest",
    )
    await neo4j_client.execute_query(
        """
        MERGE (g:Group {id: $id})
        SET g.name = $name,
            g.code = $code,
            g.group_type = $group_type,
            g.is_active = true,
            g.test_id = $test_id,
            g.Action = 'CREATE',
            g.ActedAt = datetime({timezone: 'UTC'}),
            g.ActedBy = 'pytest',
            g.CreatedAt = datetime({timezone: 'UTC'})
        """,
        {
            "id": grp.id,
            "name": grp.name,
            "code": grp.code,
            "group_type": grp.group_type,
            "test_id": test_id,
        },
    )

    enc_r4b = Encounter.model_validate(
        {
            "resourceType": "Encounter",
            "id": "enc-dr-reg-1",
            "status": "finished",
            "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
        }
    )
    dr_r4b = DiagnosticReport.model_validate(
        {
            "resourceType": "DiagnosticReport",
            "id": "dr-reg-1",
            "status": "final",
            "code": {"text": "CT CHEST"},
            "encounter": {"reference": "Encounter/enc-dr-reg-1"},
            "conclusion": "No acute cardiopulmonary abnormality.",
        }
    )
    upsert_res = await fhir_svc.upsert_relevant_resources(
        EncRelevantResources(encounter=enc_r4b, diagnostic_reports=[dr_r4b]),
        test_id=test_id,
        acted_by="pytest",
    )
    enc_node_id = next(n["id"] for n in upsert_res["nodes"] if n["label"] == "Encounter")
    dr_node_id = next(n["id"] for n in upsert_res["nodes"] if n["label"] == "DiagnosticReport")
    link_res = await fhir_svc.link_encounter_to_group(
        encounter_id=enc_node_id,
        group_id=grp.id,
        test_id=test_id,
        acted_by="pytest",
    )
    assert link_res["linked"] is True

    rt = ReportTexts(
        report=dr_r4b,
        hasText=True,
        findings="Lungs are clear without consolidation.",
        conclusion="No acute cardiopulmonary abnormality.",
    )

    # First registration -> CREATE two :SearchDocument nodes linked via :HAS_TEXT
    reg1 = dr_svc.register_report_texts(rt, test_id=test_id, acted_by="pytest")
    assert reg1.status == STATUS_OK
    assert reg1.value is not None and len(reg1.value) == 2

    rows = await neo4j_client.execute_query(
        """
        MATCH (dr:DiagnosticReport {id: $dr_id})-[r:HAS_TEXT]->(d:SearchDocument {test_id: $test_id})
        RETURN d.id AS doc_id,
               d.text AS text,
               d.targetFieldTag AS field_tag,
               d.Action AS doc_action,
               d.vector AS vector,
               d.modelTag AS model_tag,
               r.id AS rel_id,
               r.aspect AS aspect,
               r.Action AS rel_action
        ORDER BY d.targetFieldTag
        """,
        {"test_id": test_id, "dr_id": dr_node_id},
    )
    assert len(rows) == 2
    assert [r["field_tag"] for r in rows] == [
        DiagnosticReportFieldTag.CONCLUSION,
        DiagnosticReportFieldTag.FINDINGS,
    ]
    assert [r["aspect"] for r in rows] == [
        DiagnosticReportFieldTag.CONCLUSION,
        DiagnosticReportFieldTag.FINDINGS,
    ]
    assert [r["text"] for r in rows] == [
        "No acute cardiopulmonary abnormality.",
        "Lungs are clear without consolidation.",
    ]
    assert all(r["vector"] is None and r["model_tag"] is None for r in rows)
    assert all(r["doc_action"] == "CREATE" and r["rel_action"] == "CREATE" for r in rows)

    # Re-registration -> strictly idempotent (same IDs, Action='UPDATE')
    rt.findings = "Lungs remain clear without acute consolidation."
    rt.conclusion = "No acute cardiopulmonary disease."
    reg2 = dr_svc.register_report_texts(rt, test_id=test_id, acted_by="pytest")
    assert reg2.status == STATUS_OK
    assert reg2.value is not None
    assert {d.id for d in reg2.value} == {d.id for d in reg1.value}

    rows_after = await neo4j_client.execute_query(
        """
        MATCH (dr:DiagnosticReport {id: $dr_id})-[r:HAS_TEXT]->(d:SearchDocument {test_id: $test_id})
        RETURN d.text AS text, d.Action AS doc_action, d.UpdatedAt AS updated_at, r.Action AS rel_action
        ORDER BY d.targetFieldTag
        """,
        {"test_id": test_id, "dr_id": dr_node_id},
    )
    assert len(rows_after) == 2
    assert [r["text"] for r in rows_after] == [
        "No acute cardiopulmonary disease.",
        "Lungs remain clear without acute consolidation.",
    ]
    assert all(r["doc_action"] == "UPDATE" and r["rel_action"] == "UPDATE" for r in rows_after)

    # Tenancy traversal from :SearchDocument -> :DiagnosticReport -> :Encounter -> :Group
    resolved_grp = dr_svc.group_service.my_group_sync(reg1.value[0].id, return_lost_and_found_group=False)
    assert resolved_grp is not None
    assert resolved_grp.id == grp.id

    # Lucene FULLTEXT query finds updated text immediately
    ft_hits = await neo4j_client.execute_query(
        """
        CALL db.index.fulltext.queryNodes($index_name, $q, {limit: 5})
        YIELD node, score
        WHERE node.test_id = $test_id
        MATCH (dr:DiagnosticReport)-[r:HAS_TEXT]->(node)
        RETURN node.id AS doc_id, node.targetFieldTag AS field_tag, r.aspect AS aspect, dr.id AS dr_id, score
        """,
        {
            "index_name": SEARCH_TEXT_FULLTEXT_INDEX_NAME,
            "q": "consolidation",
            "test_id": test_id,
        },
    )
    assert len(ft_hits) >= 1
    assert ft_hits[0]["field_tag"] == DiagnosticReportFieldTag.FINDINGS
    assert ft_hits[0]["dr_id"] == dr_node_id
    assert ft_hits[0]["score"] > 0


@pytest.mark.anyio
async def test_text_index_actor_end_to_end_diagnostic_report_pipeline():
    """Verify TextIndexActor indexes :DiagnosticReport-[:HAS_TEXT]->:SearchDocument without LLM_Config."""
    if not await neo4j_client.verify_connectivity():
        pytest.skip(f"Neo4j database is not reachable at {neo4j_client.settings.DB_CONNECTION_URI}")

    graph_svc = GraphService()
    await graph_svc.init_schema_constraints(force=True)

    test_id = "test_text_index_actor_e2e"
    fhir_svc = FhirService()
    await fhir_svc.cleanup_upserted_resources(test_id=test_id)

    grp = GroupNode(
        name="Text Index Actor Clinic",
        code="TXT_ACTOR_CLINIC",
        group_type="FACILITY",
        is_active=True,
        test_id=test_id,
        ActedBy="pytest",
    )
    await neo4j_client.execute_query(
        """
        MERGE (g:Group {id: $id})
        SET g.name = $name,
            g.code = $code,
            g.group_type = $group_type,
            g.is_active = true,
            g.test_id = $test_id,
            g.Action = 'CREATE',
            g.ActedAt = datetime({timezone: 'UTC'}),
            g.ActedBy = 'pytest',
            g.CreatedAt = datetime({timezone: 'UTC'})
        """,
        {
            "id": grp.id,
            "name": grp.name,
            "code": grp.code,
            "group_type": grp.group_type,
            "test_id": test_id,
        },
    )

    report_text = "Findings: Mild cardiomegaly without acute pulmonary edema.\nImpression: Mild cardiomegaly."
    enc_r4b = Encounter.model_validate(
        {
            "resourceType": "Encounter",
            "id": "enc-txt-actor-1",
            "status": "finished",
            "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
        }
    )
    dr_r4b = DiagnosticReport.model_validate(
        {
            "resourceType": "DiagnosticReport",
            "id": "dr-txt-actor-1",
            "status": "final",
            "code": {"text": "CXR PA/LAT"},
            "encounter": {"reference": "Encounter/enc-txt-actor-1"},
            "presentedForm": [
                {
                    "contentType": "text/plain",
                    "data": base64.b64encode(report_text.encode("utf-8")).decode("ascii"),
                }
            ],
        }
    )
    upsert_res = await fhir_svc.upsert_relevant_resources(
        EncRelevantResources(encounter=enc_r4b, diagnostic_reports=[dr_r4b]),
        test_id=test_id,
        acted_by="pytest",
    )
    enc_node_id = next(n["id"] for n in upsert_res["nodes"] if n["label"] == "Encounter")
    dr_node_id = next(n["id"] for n in upsert_res["nodes"] if n["label"] == "DiagnosticReport")
    link_res = await fhir_svc.link_encounter_to_group(
        encounter_id=enc_node_id,
        group_id=grp.id,
        test_id=test_id,
        acted_by="pytest",
    )
    assert link_res["linked"] is True

    actor = TextIndexActor.start()
    try:
        group_ctx = Group(id=grp.id, name=grp.name, code=grp.code, group_type=grp.group_type, is_active=True)
        res1 = actor.ask(
            TextIndexMessage(
                method=TextIndexMethod.DIAGNOSTIC_REPORT,
                resource=dr_r4b,
                group_context=group_ctx,
                test_id=test_id,
                acted_by="pytest",
            ),
            timeout=10.0,
        )
        assert res1["success"] is True
        assert res1["method"] == str(TextIndexMethod.DIAGNOSTIC_REPORT)
        assert res1["report_id"] == "dr-txt-actor-1"
        assert res1["registered_count"] == 2
        assert len(res1["document_ids"]) == 2

        res2 = actor.ask(
            TextIndexMessage(
                method=TextIndexMethod.DIAGNOSTIC_REPORT,
                resource=dr_r4b,
                group_id=grp.id,
                test_id=test_id,
                acted_by="pytest",
            ),
            timeout=10.0,
        )
        assert res2["success"] is True
        assert set(res2["document_ids"]) == set(res1["document_ids"])
    finally:
        actor.stop()

    rows = await neo4j_client.execute_query(
        """
        MATCH (dr:DiagnosticReport {id: $dr_id})-[r:HAS_TEXT]->(d:SearchDocument {test_id: $test_id})
        RETURN d.id AS doc_id, d.targetFieldTag AS field_tag, d.text AS text,
               d.vector AS vector, r.aspect AS aspect
        ORDER BY d.targetFieldTag
        """,
        {"test_id": test_id, "dr_id": dr_node_id},
    )
    assert len(rows) == 2
    assert [r["field_tag"] for r in rows] == [
        DiagnosticReportFieldTag.CONCLUSION,
        DiagnosticReportFieldTag.FINDINGS,
    ]
    assert [r["text"] for r in rows] == [
        "Mild cardiomegaly.",
        "Mild cardiomegaly without acute pulmonary edema.",
    ]
    assert all(r["vector"] is None for r in rows)
