"""Service for managing group-scoped HL7 v2 MLLP configurations in Neo4j."""

from __future__ import annotations

from typing import Any, Dict, List, LiteralString, Optional

from gosmart_graphite.actor.audit_actor import record_audit
from gosmart_graphite.core.logging import get_logger
from gosmart_graphite.db.neo4j import Neo4jClient, neo4j_client
from gosmart_graphite.model.audit import AuditAction
from gosmart_graphite.model.auditable import to_negated_relation_type
from gosmart_graphite.model.hl7_config import (
    HasHl7ConfigRelation,
    HL7ConfigurationCreateRequest,
    HL7ConfigurationNode,
    HL7ConfigurationUpdateRequest,
)
from gosmart_graphite.service.fhir_config_service import fhir_config_service
from gosmart_graphite.service.system_service import clean_neo4j_value, normalize_test_id

logger = get_logger("gosmart_gs.hl7_config")


def _dict_to_hl7_config_response(
    data: Dict[str, Any],
    groups: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Map raw Neo4j HL7Configuration properties into a standardized response dictionary."""
    clean = clean_neo4j_value(data)

    group_summaries: List[Dict[str, Any]] = []
    group_ids: List[str] = []
    for grp in groups or []:
        if not grp:
            continue
        clean_grp = clean_neo4j_value(grp)
        gid = clean_grp.get("id")
        if gid and gid not in group_ids:
            group_ids.append(gid)
            group_summaries.append(
                {
                    "id": gid,
                    "name": clean_grp.get("name", ""),
                    "code": clean_grp.get("code", ""),
                    "group_type": clean_grp.get("group_type"),
                }
            )

    raw_msg_types = clean.get("allowed_message_types") or ["ORU^R01"]
    if isinstance(raw_msg_types, str):
        allowed_types = [t.strip().upper() for t in raw_msg_types.split(",") if t.strip()]
    else:
        allowed_types = [str(t).strip().upper() for t in raw_msg_types if str(t).strip()]

    return {
        "id": clean.get("id", ""),
        "host": clean.get("host", "0.0.0.0"),
        "port": int(clean.get("port", 2575)),
        "app_name": clean.get("app_name", "GOSMART_GRAPHITE"),
        "facility": clean.get("facility", "GOSMART_HEALTH"),
        "enabled": bool(clean.get("enabled", True)),
        "allowed_message_types": allowed_types or ["ORU^R01"],
        "group_id": group_ids[0] if group_ids else None,
        "group_ids": group_ids,
        "groups": group_summaries,
        "test_id": clean.get("test_id"),
        "action": clean.get("Action", "CREATE"),
        "created_at": clean.get("CreatedAt"),
        "updated_at": clean.get("UpdatedAt"),
    }


def _node_props_payload(cfg_node: HL7ConfigurationNode) -> Dict[str, Any]:
    return {
        "id": cfg_node.id,
        "host": cfg_node.host,
        "port": cfg_node.port,
        "app_name": cfg_node.app_name,
        "facility": cfg_node.facility,
        "enabled": cfg_node.enabled,
        "allowed_message_types": cfg_node.allowed_message_types,
        "test_id": cfg_node.test_id,
        "ActedBy": cfg_node.ActedBy,
    }


class HL7ConfigService:
    """Service managing Neo4j-persisted, group-scoped HL7 v2 MLLP configurations."""

    def __init__(self, client: Optional[Neo4jClient] = None) -> None:
        self.client = client or neo4j_client

    async def _check_port_conflict(
        self,
        port: int,
        exclude_id: Optional[str] = None,
        test_id: Optional[str] = None,
    ) -> None:
        """Raise ValueError if another active HL7Configuration already uses the given port."""
        query: LiteralString = """
        MATCH (h:HL7Configuration)
        WHERE h.port = $port
          AND (h.Action IS NULL OR h.Action <> 'DELETE')
          AND coalesce(h.enabled, true) = true
          AND ($exclude_id IS NULL OR h.id <> $exclude_id)
          AND (
            (($test_id IS NULL OR $test_id = '') AND (h.test_id IS NULL OR trim(toString(h.test_id)) = ''))
            OR ($test_id IS NOT NULL AND $test_id <> '' AND h.test_id = $test_id)
          )
        RETURN h.id AS id
        LIMIT 1
        """
        records = await self.client.execute_query(
            query,
            {"port": port, "exclude_id": exclude_id, "test_id": test_id},
        )
        if records:
            raise ValueError(f"Port {port} is already assigned to active HL7Configuration '{records[0]['id']}'.")

    async def create_hl7_config(
        self,
        config_data: HL7ConfigurationCreateRequest | Dict[str, Any],
        assign_group_id: Optional[str] = None,
        acted_by: str = "system",
        test_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create an HL7Configuration node and assign it via (:Group)-[:HAS_HL7_CONFIG]->(:HL7Configuration)."""
        req = (
            config_data
            if isinstance(config_data, HL7ConfigurationCreateRequest)
            else HL7ConfigurationCreateRequest(**config_data)
        )
        effective_group_id = assign_group_id if assign_group_id is not None else req.group_id
        norm_test_id = normalize_test_id(test_id if test_id is not None else req.test_id)

        target_group = await fhir_config_service.resolve_target_group(
            group_id=effective_group_id,
            test_id=norm_test_id,
        )
        target_group_id = target_group["id"]

        cfg_node = HL7ConfigurationNode(
            host=req.host or "0.0.0.0",
            port=req.port,
            app_name=req.app_name or "GOSMART_GRAPHITE",
            facility=req.facility or "GOSMART_HEALTH",
            enabled=req.enabled,
            allowed_message_types=req.allowed_message_types,
            test_id=norm_test_id,
            ActedBy=acted_by,
        )
        if cfg_node.enabled:
            await self._check_port_conflict(port=cfg_node.port, exclude_id=cfg_node.id, test_id=norm_test_id)

        props = _node_props_payload(cfg_node)
        rel = HasHl7ConfigRelation(
            start_node_id=target_group_id,
            end_node_id=cfg_node.id,
            test_id=norm_test_id,
            ActedBy=acted_by,
        )
        neg_type = to_negated_relation_type("HAS_HL7_CONFIG")

        async def _create_tx(tx: Any) -> tuple[Dict[str, Any], List[Dict[str, Any]]]:
            res = await tx.run(
                f"""
                MATCH (tg:Group {{id: $target_group_id}})
                MERGE (h:HL7Configuration {{id: $props.id}})
                ON CREATE SET h += $props,
                              h.Action = 'CREATE',
                              h.ActedAt = datetime({{timezone: 'UTC'}}),
                              h.CreatedAt = datetime({{timezone: 'UTC'}})
                ON MATCH SET  h += $props,
                              h.Action = CASE WHEN h.Action = 'DELETE' THEN 'RESTORE' ELSE 'UPDATE' END,
                              h.ActedAt = datetime({{timezone: 'UTC'}}),
                              h.UpdatedAt = datetime({{timezone: 'UTC'}})
                WITH tg, h
                OPTIONAL MATCH (tg)-[stale_not:{neg_type}]->(h)
                DELETE stale_not
                WITH tg, h
                MERGE (tg)-[r:HAS_HL7_CONFIG {{id: $rel_id}}]->(h)
                ON CREATE SET r.test_id = $test_id,
                              r.Action = 'CREATE',
                              r.ActedAt = datetime({{timezone: 'UTC'}}),
                              r.ActedBy = $acted_by,
                              r.CreatedAt = datetime({{timezone: 'UTC'}})
                ON MATCH SET  r.test_id = coalesce($test_id, r.test_id),
                              r.Action = 'UPDATE',
                              r.ActedAt = datetime({{timezone: 'UTC'}}),
                              r.ActedBy = $acted_by,
                              r.UpdatedAt = datetime({{timezone: 'UTC'}})
                WITH h
                OPTIONAL MATCH (g:Group)-[gr:HAS_HL7_CONFIG]->(h)
                WHERE (gr.Action IS NULL OR gr.Action <> 'DELETE')
                  AND (g.Action IS NULL OR g.Action <> 'DELETE')
                RETURN properties(h) AS config, collect(DISTINCT properties(g)) AS groups
                """,
                target_group_id=target_group_id,
                props=props,
                rel_id=rel.id,
                test_id=norm_test_id,
                acted_by=acted_by,
            )
            rec = await res.single()
            if not rec:
                return {}, []
            return rec.get("config", {}), rec.get("groups", [])

        saved_props, groups = await self.client.execute_write_tx(_create_tx)
        resp = _dict_to_hl7_config_response(saved_props, groups)

        record_audit(
            action=AuditAction.HL7_CONFIGURATION_CREATED,
            actor_id=f"user:{acted_by}",
            actor=acted_by,
            target_id=f"hl7_config:{cfg_node.id}",
            target=f"HL7Configuration {cfg_node.host}:{cfg_node.port}",
            status_code=200,
            status_message=f"HL7Configuration port={cfg_node.port} registered",
            severity="INFO",
            result="HL7 configuration persisted in Neo4j",
            details={
                "host": cfg_node.host,
                "port": cfg_node.port,
                "app_name": cfg_node.app_name,
                "facility": cfg_node.facility,
                "enabled": cfg_node.enabled,
                "assigned_group_id": target_group_id,
            },
            test_id=norm_test_id,
        )
        return resp

    async def list_hl7_configs(
        self,
        group_id: Optional[str] = None,
        enabled_only: bool = False,
        test_id: Optional[str] = None,
        include_tests: bool = False,
    ) -> List[Dict[str, Any]]:
        """List active HL7Configuration nodes with their associated Groups."""
        norm_test_id = normalize_test_id(test_id)
        query: LiteralString = """
        MATCH (h:HL7Configuration)
        WHERE (h.Action IS NULL OR h.Action <> 'DELETE')
          AND (NOT $enabled_only OR coalesce(h.enabled, true) = true)
          AND (
            $include_tests
            OR ($test_id IS NOT NULL AND $test_id <> '' AND h.test_id = $test_id)
            OR (($test_id IS NULL OR $test_id = '') AND (h.test_id IS NULL OR trim(toString(h.test_id)) = ''))
          )
        OPTIONAL MATCH (g:Group)-[r:HAS_HL7_CONFIG]->(h)
        WHERE (r.Action IS NULL OR r.Action <> 'DELETE')
          AND (g.Action IS NULL OR g.Action <> 'DELETE')
          AND coalesce(g.is_active, true) = true
        WITH h, collect(DISTINCT properties(g)) AS groups
        WHERE $group_id IS NULL OR $group_id = '' OR any(grp IN groups WHERE grp.id = $group_id)
        RETURN properties(h) AS config, groups
        ORDER BY h.port ASC
        """
        records = await self.client.execute_query(
            query,
            {
                "group_id": group_id.strip() if isinstance(group_id, str) and group_id.strip() else None,
                "enabled_only": enabled_only,
                "test_id": norm_test_id,
                "include_tests": include_tests,
            },
        )
        return [_dict_to_hl7_config_response(r.get("config", {}), r.get("groups", [])) for r in records]

    async def get_hl7_config(self, config_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a single active HL7Configuration by deterministic ID."""
        query: LiteralString = """
        MATCH (h:HL7Configuration {id: $config_id})
        WHERE (h.Action IS NULL OR h.Action <> 'DELETE')
        OPTIONAL MATCH (g:Group)-[r:HAS_HL7_CONFIG]->(h)
        WHERE (r.Action IS NULL OR r.Action <> 'DELETE')
          AND (g.Action IS NULL OR g.Action <> 'DELETE')
        RETURN properties(h) AS config, collect(DISTINCT properties(g)) AS groups
        """
        records = await self.client.execute_query(query, {"config_id": config_id})
        if not records:
            return None
        return _dict_to_hl7_config_response(records[0].get("config", {}), records[0].get("groups", []))

    async def update_hl7_config(
        self,
        config_id: str,
        update_data: HL7ConfigurationUpdateRequest | Dict[str, Any],
        acted_by: str = "system",
    ) -> Optional[Dict[str, Any]]:
        """Update mutable properties of an active HL7Configuration node."""
        existing = await self.get_hl7_config(config_id)
        if not existing:
            return None

        req = (
            update_data
            if isinstance(update_data, HL7ConfigurationUpdateRequest)
            else HL7ConfigurationUpdateRequest(**update_data)
        )
        updates = req.model_dump(exclude_none=True)
        if not updates:
            return existing

        new_port = updates.get("port", existing["port"])
        new_enabled = updates.get("enabled", existing["enabled"])
        if new_enabled:
            await self._check_port_conflict(
                port=int(new_port),
                exclude_id=config_id,
                test_id=existing.get("test_id"),
            )

        query: LiteralString = """
        MATCH (h:HL7Configuration {id: $config_id})
        WHERE (h.Action IS NULL OR h.Action <> 'DELETE')
        SET h += $updates,
            h.Action = 'UPDATE',
            h.ActedAt = datetime({timezone: 'UTC'}),
            h.ActedBy = $acted_by,
            h.UpdatedAt = datetime({timezone: 'UTC'})
        WITH h
        OPTIONAL MATCH (g:Group)-[r:HAS_HL7_CONFIG]->(h)
        WHERE (r.Action IS NULL OR r.Action <> 'DELETE')
          AND (g.Action IS NULL OR g.Action <> 'DELETE')
        RETURN properties(h) AS config, collect(DISTINCT properties(g)) AS groups
        """
        records = await self.client.execute_query(
            query,
            {"config_id": config_id, "updates": updates, "acted_by": acted_by},
        )
        if not records:
            return None
        resp = _dict_to_hl7_config_response(records[0].get("config", {}), records[0].get("groups", []))
        record_audit(
            action=AuditAction.HL7_CONFIGURATION_CHANGED,
            actor_id=f"user:{acted_by}",
            actor=acted_by,
            target_id=f"hl7_config:{config_id}",
            target=f"HL7Configuration {resp['host']}:{resp['port']}",
            status_code=200,
            status_message="HL7Configuration updated",
            severity="INFO",
            result="HL7 configuration updated in Neo4j",
            details=updates,
            test_id=existing.get("test_id"),
        )
        return resp

    async def delete_hl7_config(self, config_id: str, acted_by: str = "system") -> bool:
        """Soft-delete an HL7Configuration node (Action = 'DELETE')."""
        query: LiteralString = """
        MATCH (h:HL7Configuration {id: $config_id})
        WHERE (h.Action IS NULL OR h.Action <> 'DELETE')
        SET h.Action = 'DELETE',
            h.enabled = false,
            h.ActedAt = datetime({timezone: 'UTC'}),
            h.ActedBy = $acted_by,
            h.UpdatedAt = datetime({timezone: 'UTC'})
        RETURN h.id AS id, h.port AS port, h.test_id AS test_id
        """
        records = await self.client.execute_query(query, {"config_id": config_id, "acted_by": acted_by})
        if not records:
            return False
        record_audit(
            action=AuditAction.HL7_CONFIGURATION_REMOVED,
            actor_id=f"user:{acted_by}",
            actor=acted_by,
            target_id=f"hl7_config:{config_id}",
            target=f"HL7Configuration port={records[0].get('port')}",
            status_code=200,
            status_message="HL7Configuration soft-deleted",
            severity="INFO",
            result="HL7 configuration removed",
            test_id=records[0].get("test_id"),
        )
        return True


hl7_config_service = HL7ConfigService()
