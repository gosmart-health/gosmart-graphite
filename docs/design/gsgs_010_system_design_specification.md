# System Design Specification (SDS) / Software Architecture Description

**Document ID:** SDS-GSGS-001  
**Project:** `gosmart-graphite`  
**Regulatory Standard Alignment:** IEC 62304 Clause 5.3 / 5.4, FDA 21 CFR 820.30, ISO 13485:2016 Clause 7.3  

---

## 1. Executive Summary & Architectural Scope

`gosmart-graphite` is a graph-native, headless **Vendor Neutral Archive (VNA)** and medical imaging knowledge engine. Built on **Python 3.14**, **FastAPI**, **Pydantic**, **Neo4j**, **pydicom**, **pynetdicom**, **Pykka**, and **Model Context Protocol (MCP)**, the software provides:
1. Full DICOM Upper Layer network communication (DIMSE: C-STORE, C-FIND, C-GET, C-MOVE, C-ECHO).
2. Deep graph-topological persistence in Neo4j capturing the hierarchical clinical relationships (`Patient -> Study -> Series -> Instance`) and cross-study query topologies.
3. Concurrent, non-blocking ingestion and graph indexing via Pykka actors.
4. Embedded Model Context Protocol (MCP) server over Server-Sent Events (SSE).
5. Headless terminal management via the `gosmart-graphite` CLI (with zero dependency on client web UIs).
6. Industrial-strength structured logging via `structlog` with arbitrary JSON values and 7-day auto-rotating file handlers.

---

## 2. System Subsystem Architecture

```mermaid
graph TD
    CLI[Headless CLI: gosmart-gs<br/>Typer & Rich] -->|Control & Query| CoreServices
    MCPAgent[AI Agents / MCP Clients] -->|SSE /mcp/sse or STDIO| MCPServer[MCP Server<br/>service/mcp_service.py]
    RemoteSCU[DICOM Modality / PACS / SCU] -->|DIMSE TCP :11112<br/>C-STORE, C-FIND, C-GET, C-MOVE, C-ECHO| PyNetDicom[PyNetDicom Service<br/>service/pynetdicom_service.py]
    RESTClient[HTTP / REST Client] -->|FastAPI :8086 /api/v1| APIRouter[API Subsystem<br/>api/v1/router.py]

    subgraph CoreServices [Core Application Services]
        APIRouter --> StructlogMW[Request Tracing Middleware<br/>main.py]
        MCPServer --> DicomService[DICOM Service<br/>service/dicom_service.py]
        PyNetDicom --> DicomService
        APIRouter --> DicomService
        
        DicomService -->|Dispatch Ingestion Task| PykkaActor[DicomIngestionActor<br/>actor/dicom_ingestion_actor.py]
        PykkaActor -->|Sync Graph Save| GraphService[Graph Service<br/>service/graph_service.py]
        MCPServer --> GraphService
        APIRouter --> GraphService
    end

    subgraph StorageAndPersistence [Persistence Layer]
        DicomService -->|Raw Part-10 .dcm Write| FileStorage[(Storage Root<br/>STORAGE_ROOT_URI)]
        GraphService -->|Async / Sync Cypher Bolt| Neo4jDB[(Neo4j Knowledge Graph<br/>Patient->Study->Series->Instance)]
        CoreServices -->|Structured JSON Logs| LogEngine[structlog Engine<br/>7-Day TimedRotatingFileHandler]
    end
```

---

## 3. Subsystem Decomposition & Contracts

### 3.1 Core Subsystem (`core/`)
* **`config.py`**: Pydantic Settings implementation enforcing the `GOSMART_GS_` environment variable prefix:
  - `DB_CONNECTION_URI`, `DB_USER`, `DB_PASSWORD`, `DB_DATABASE`, `DB_CONNECT_RETRY_TIMEOUT_SEC`, `DB_CONNECT_RETRY_INITIAL_DELAY_SEC`, `DB_CONNECT_RETRY_MAX_DELAY_SEC`
  - `STORAGE_ROOT_URI`
  - `DEV_MODE`, `HOST`, `PORT`, `RELOAD`
  - `LOG_LEVEL`, `LOG_FORMAT`, `LOG_DIR`, `LOG_FILE`, `LOG_ROTATION_DAYS`, `LOG_BACKUP_COUNT`, `LOG_TO_FILE`
  - `DICOM_AE_TITLE`, `DICOM_SCP_PORT`, `DICOM_MAX_PDU`
  - `LLM_CONFIG_ENCRYPTION_KEY`: Optional Fernet key or passphrase for encrypting stored `LLM_Config` `api_key` values at rest in Neo4j
* **`security.py`**: Password hashing (Argon2id), JWT signing/decoding, API key hashing, and `LLM_Config` secret utilities (`is_env_var_reference`, `classify_llm_api_key`, `encrypt_llm_api_key`, `resolve_llm_api_key`, `mask_llm_api_key`).
* **`auth_dependency.py`**: FastAPI dependencies (`get_current_user`, `get_current_group_context`, `require_roles`) plus `ContextVar` active group propagation (`get_active_group_id`, `set_active_group_id`, `reset_active_group_id`).
* **`logging.py`**: Industrial-strength `structlog` logging engine:
  - Dual output: Console (`JSONRenderer` or `ConsoleRenderer`) and File (`TimedRotatingFileHandler` with `JSONRenderer`).
  - 7-day auto-rotation (`when="D", interval=7`) with backup retention (`backupCount=8`).
  - Contextvars tracing via `bind_log_context()` and `clear_log_context()`.
  - ProcessorFormatter integration routing standard library loggers (`uvicorn`, `fastapi`, `neo4j`, `pydicom`, `pynetdicom`, `pykka`).

### 3.2 Database Subsystem (`db/`)
* **`neo4j.py`**: Manages Neo4j driver lifecycles and transactions:
  - Async driver (`AsyncGraphDatabase.driver`) for FastAPI and MCP coroutines.
  - Synchronous driver (`GraphDatabase.driver`) for Pykka threading actors.
  - Managed explicit write transactions (`execute_write_tx`, `execute_write_tx_sync`) guaranteeing atomic relationship swaps and retries.
  - Connection pooling and verification (`verify_connectivity`).
* **`schema_loader.py` & Consolidated `.cypher` Schema Scripts**:
  - Schema DDL is consolidated into five focused `.cypher` files loaded in deterministic order from an explicit, immutable allowlist (`SCHEMA_SCRIPT_FILES`) rather than directory scanning to prevent arbitrary Cypher script injection:
    - `system_schema.cypher`: `System`, `User`, `Identity`, `Authenticator`, `Group`, and `AuditLog` uniqueness constraints plus `BELONGS_TO` / `NOT_BELONGS_TO` relationship indexes.
    - `config_schema.cypher`: `DICOMConfiguration`, `FHIRConfiguration`, and `LLM_Config` constraints/indexes (`llm_config_tag_idx`) plus configuration association relationship indexes (`HAS_LLM_CONFIG`, `HAS_FHIR_CONFIG`, `HAS_DICOM_CONFIGURATION`, `SERVES`, and `NOT_*` counterparts).
    - `dicom_schema.cypher`: Deterministic `id` and DICOM UID uniqueness constraints for `Patient`, `Study`, `Series`, and `Instance`.
    - `fhir_schema.cypher`: FHIR R4B resource uniqueness constraints, property indexes, and cross-domain `Study.accession_number` index.
    - `search_schema.cypher`: `:SearchDocument` uniqueness constraint (`id`), property indexes (`test_id`, `targetFieldTag`), relationship indexes (`HAS_TEXT`, `NOT_HAS_TEXT`), and Lucene `CREATE FULLTEXT INDEX` (`report_text_fulltext_idx` on `(:SearchDocument).text`, analyzer `'standard-no-stop-words'`, `eventually_consistent: false`).
  - **Fail-fast & Triage Semantics**: Missing manifest scripts, lexical/parse errors, or Cypher execution errors raise a non-negotiable `SchemaInitializationError` logging the exact script filename, 1-based line number(s) (including Neo4j column offsets when available), failing statement, and underlying database error, aborting startup.
  - **Startup Connectivity Policy (`GOSMART_GS_DEV_MODE`)**: In production (`DEV_MODE=false`), `GraphService.init_schema_constraints()` automatically retries Neo4j connectivity with capped exponential backoff (`GOSMART_GS_DB_CONNECT_RETRY_TIMEOUT_SEC`, default `600s`; `0` = indefinite) to ride out transient cloud outages or upgrades before raising `SchemaInitializationError`. Setting `GOSMART_GS_DEV_MODE=true` relaxes offline Neo4j connectivity during local development.

### 3.3 Data Models Subsystem (`model/`)
* **`auditable.py`**: Auditable base entities, deterministic ID derivation, and relation negation helpers:
  - `generate_deterministic_id()`: Computes deterministic UUIDv5 from canonical JSON-serialized identity subsets.
  - `Auditable`: Base model providing `id`, `test_id`, `Action` (`CREATE`, `UPDATE`, `DELETE`, `RESTORE`), `ActedAt`, `ActedBy`, `CreatedAt`, `UpdatedAt`, and `ExpiresAt` (all timestamps Cypher `datetime({timezone: 'UTC'})`).
  - `AuditableNode`: Base node with single static class label enforcement (`__label__`).
  - `AuditableRelation`: Base relationship with single static class type enforcement (`__type__`) and reserved `NOT_` negation semantics.
  - Relation negation helpers: `to_negated_relation_type()`, `to_positive_relation_type()`, `is_negated_relation_type()`.
* **`dicom_config.py`**: DICOM protocol configuration graph models and API DTOs:
  - `DICOMConfigurationNode` (`:DICOMConfiguration`) and `HasDicomConfigurationRelation` (`HAS_DICOM_CONFIGURATION`): DIMSE/DICOMweb parameters, TLS security settings, services, transfer syntaxes, default `storage_root_uri`, and promiscuous mode support.
  - `DICOMConfigurationGroupSummary`, `DICOMConfigurationResponse`, `DICOMConfigurationCreateRequest`, `DICOMConfigurationUpdateRequest`: Request/response DTOs for DICOM configuration CRUD.
* **`graph.py`**: Concrete graph domain models and generic query models:
  - Concrete Nodes: `PatientNode` (`:Patient`), `StudyNode` (`:Study`), `SeriesNode` (`:Series`), `InstanceNode` (`:Instance`), `SystemNode` (`:System`), `FHIRConfigurationNode` (`:FHIRConfiguration`), `TransferStatusNode` (`:TransferStatus`).
  - Concrete Relationships: `HasStudyRelation` (`HAS_STUDY`), `HasSeriesRelation` (`HAS_SERIES`), `HasInstanceRelation` (`HAS_INSTANCE`).
  - Generic query models: `CypherQueryRequest`, `GraphNode`, `GraphRelationship`, `GraphQueryResult`.
* **`system.py`**: Pydantic DTO models for system metadata and lifecycle operations:
  - `SystemResponse`, `SystemUpdateRequest`: Root environment metadata with owner contact information and serial numbers.
  - `SystemBootstrapResponse`, `TestCleanupResponse`: Idempotent environment initialization and test cleanup status.
* **`llm.py`**: Dynamic, group-scoped LLM configuration models:
  - `LLM_Config` (`LLMConfigNode`, `__label__ = "LLM_Config"`): Auditable node capturing `tag` (globally unique purpose key), normalized `provider`, `model`, `url`, `dimensions`, `dimensions_truncated` (validated `<= dimensions`), `api_key`, `location`, `project_id`, `extra_config`, and `description`.
  - `HasLlmConfigRelation` (`__type__ = "HAS_LLM_CONFIG"`): Links sponsoring `(:Group)` to `(:LLM_Config)`.
  - API/CLI DTOs: `LLMConfigCreateRequest`, `LLMConfigUpdateRequest`, `LLMConfigAssignRequest`, `LLMConfigGroupSummary`, `LLMConfigResponse` (always masks `api_key` and exposes `has_api_key` and `api_key_source`).
* **`search_document.py`**: Decoupled full-text search document graph models:
  - `SearchDocument` (`SearchDocumentNode`, `__label__ = "SearchDocument"`): Auditable model-agnostic node storing `text` (indexed by `report_text_fulltext_idx`) and `targetFieldTag` (e.g., `FINDINGS`, `CONCLUSION`) with target-scoped deterministic UUIDv5 `id` generation — no persisted vectors or `modelTag`.
  - `HasTextRelation` (`__type__ = "HAS_TEXT"`): Auditable relationship linking `(target domain node)-[:HAS_TEXT {aspect}]->(:SearchDocument)` (soft-dissociates to `NOT_HAS_TEXT`).
  - `DiagnosticReportFieldTag` (`StrEnum`): Canonical field/aspect tags (`FINDINGS`, `CONCLUSION`) for indexed `DiagnosticReport` sections.
* **`search.py`**: Hybrid search DTO models:
  - `SearchIncludeLabel` (`StrEnum`): Opt-in context node labels (`Encounter`, `FHIR_Patient`, `ImagingStudy`, `Patient`, `Study`).
  - `SearchResult`: Deduplicated target node match (`score`, `lucene_score`, `matched_query`, `node_label`, `node_id`, `text`, `target_field_tag`, `model_tag`, `document_id`, `is_deleted`, plus optional hydrated `encounter`, `fhir_patient`, `imaging_studies`, `patient`, and `studies` fields).
* **`dicom.py`**: Pydantic models for domain entities:
  - `PatientModel`: `patient_id`, `patient_name`, `patient_birth_date`, `patient_sex`
  - `StudyModel`: `study_instance_uid`, `study_date`, `study_time`, `study_description`, `accession_number`
  - `SeriesModel`: `series_instance_uid`, `series_number`, `modality`, `series_description`, `body_part_examined`
  - `InstanceModel`: `sop_instance_uid`, `sop_class_uid`, `instance_number`, `transfer_syntax_uid`, `storage_uri`, `file_size_bytes`
  - `DicomHierarchy`: Composite clinical hierarchy model with `test_id`, `acted_by`, `expires_at`, and conversion helpers `to_nodes()` / `to_relations()`.
* **`media.py`**: Storage domain models (`StorageScheme`, `ParsedStorageUri`, `MediaMetadata`).
* **`health.py`**: Health models (`ServiceHealth`, `HealthResponse`).

### 3.4 Services Subsystem (`service/`)
* **`system_service.py`**:
  - `bootstrap_system()`: Ensures the root `System` node exists with default organizational placeholders and connects the primary promiscuous DICOM configuration (`ae_title="*"`) matching `config.py`.
  - `cleanup_all_test_data()`: Full test cleanup routine across property graph labels (`System`, `DICOMConfiguration`, `Instance`, `Patient`, `Series`, `Study`) where `test_id` is defined and non-empty. Drains associated ephemeral test SCP instances and detaches/deletes nodes with label breakdown.
  - Manages full CRUD operations for `System` and `DICOMConfiguration` nodes.
  - Handles relationship soft-deletion (`NOT_HAS_DICOM_CONFIGURATION`) and restoration (`HAS_DICOM_CONFIGURATION`).
* **`llm_config_service.py`**:
  - Async and `_sync` Neo4j persistence for `(:LLM_Config)` nodes and `(:Group)-[:HAS_LLM_CONFIG]->(:LLM_Config)` links.
  - `resolve_target_group()`: Matches active `Group` by `id`, `name`, or `code` (defaults to `'GoSmart Health'`; fails on 0 or `>1` matches).
  - `upsert_llm_config()`: Overwrite clones prior canonical state to `<id>__archived__<hex>` (`Action='DELETE'`) with `[:NOT_HAS_LLM_CONFIG]` links on previously linked groups while preserving active `[:HAS_LLM_CONFIG]` links across all sponsoring groups.
  - `resolve_config_for_group()` / `resolve_config_for_group_sync()`: Upward `(:Group)-[:BELONGS_TO*0..]->(:Group)` shortest-path resolution with `'GoSmart Health'` fallback; raises on same-depth ambiguity.
* **`genkit_client.py`**:
  - Shared provider resolution (`ollama`, `googleai`, `vertexai`), model identifier normalization, client construction, and thread-safe `GenkitClientCache` keyed by `(provider, client_fingerprint)`. Reused by both `EmbeddingService` and `QueryExpansionService`.
* **`embedding_service.py`**:
  - `EmbeddingService` (aliased as `VectorService`) dynamically resolves active `LLM_Config` (default `tag='embedding-v1'`) for the active `Group` (`ContextVar` or explicit `group_id`) via `genkit_client.py`.
  - Exposes `resolve_config_async()` for single-resolution batch reranking, supports `dimensions` (e.g., `output_dimensionality`) and Matryoshka `dimensions_truncated` post-truncation with L2 vector normalization and similarity scoring (`compute_cosine_scores`).
* **`query_expansion_service.py`**:
  - `QueryExpansionService` (singleton `query_expansion_service`) resolves group-scoped `LLM_Config` (default `tag='query-expansion'`) and generates up to `DEFAULT_MAX_ALTERNATES = 3` concise clinical/radiology alternate search phrases via Genkit structured output (`QueryExpansionOutput`, with JSON text fallback).
  - Gracefully logs a `WARNING` and returns `[]` on unconfigured LLM, timeout, or provider/parse errors so `SearchService` falls back to the original query only.
* **`search_service.py`**:
  - `SearchService` (singleton `search_service`) provides synchronous `search()` (delegating to `search_async()`) and asynchronous `search_async()` hybrid retrieve-and-rerank search:
    1. Expands the original query with up to 3 alternates via `QueryExpansionService`.
    2. Queries Neo4j's Lucene `FULLTEXT` index (`report_text_fulltext_idx`) with escaped `OR`-combined phrases, enforcing `group_id` BFS tenancy scope (`UPWARD_GROUP_RELATION_TYPES`), `test_id` isolation, `target_field_tags`, `target_labels`, and soft-delete filters. Over-fetches `min(candidate_k * 4, 1000)` raw Lucene hits when filters are active before capping surviving candidates at `candidate_k = min(max(limit * 5, 50), 200)`.
    3. Vectorizes queries (`is_query=True`) and uncached unique candidate texts (`is_query=False`) concurrently under `asyncio.Semaphore`, backed by a thread-safe `EmbeddingLRUCache` keyed by `(client_fingerprint, model_name, dims, sha256(text))`.
    4. Scores candidates by `max(cosine(candidate, q_i))` across `[original, *alternates]` (recording `matched_query` and raw `lucene_score`), deduplicates per target `node_id`, applies `min_score`, sorts deterministically, and slices to `limit`.
    5. Runs post-LIMIT opt-in context hydration for `SearchIncludeLabel` nodes strictly on the winning `<= limit` target IDs.
  - Eagerly loads the bundled `gosmart-clinical-nlu` spaCy intent models (`GOSMART_GS_NLU_MODEL_PATH`, default `./nlu_models/intent_models.zip`, built from `training/`) during `__init__()` with mtime/size-keyed caching and exposes `parse_utterance(utterance, *, ref_date=None) -> ParsedUtterance` and `nlu_ready` to classify clinical intents and extract typed slots directly from natural-language queries. Extended intent specs in `gosmart_graphite.nlu.intents` (registered via the `gosmart_clinical_nlu.intents` entry-point group) add `accession_number` (`ACCESSION_NUMBER`) slot extraction to `find_study` and `get_report`.
* **`media_service.py`**:
  - Storage-agnostic media service implementing unified read, write, exists, delete, stat, list_files, copy, move, and DICOM dataset read/write.
  - Multi-provider URI support: Local files (`file://`), Windows UNC (`\\server\share`), Google Cloud Storage (`gs://`), Amazon S3 (`s3://`), and Azure Blob (`az://` or `azure://`).
  - Standard SDK environment credential auto-discovery (GCP, AWS, Azure).
  - Fully asynchronous core methods (`async def`) with thread-safe `run_sync()` execution helpers for Pykka actors and main thread callers.
* **`dicom_service.py`**:
  - `parse_dataset()` / `parse_file()`: Parses DICOM header into `DicomHierarchy`.
  - `save_raw_dicom()`: Persists binary files into `STORAGE_ROOT_URI/{sop_uid}.dcm` using `media_service`.
  - `create_mock_dicom()`: Synthesizes valid in-memory FileDataset for automated testing.
* **`graph_service.py`**:
  - Executes merge Cypher queries to persist DICOM hierarchy in Neo4j with full audit tracking.
  - Atomically swaps relationships under explicit write transactions (`soft_delete_relationship` cloning properties to `NOT_<rel_type>`, and `restore_relationship`).
  - Node soft-deletion and restoration (`soft_delete_node`, `restore_node`).
  - Pre-test cleanup routine (`cleanup_test_data`) isolating ephemeral test entities.
  - Query methods: `list_patients()`, `get_patient_graph()`, `execute_custom_query()` with test isolation and deletion filtering.
* **`pynetdicom_service.py`**:
  - Manages dynamic multi-SCP server instances (`SCPInstance`) based on active `(:DICOMConfiguration)` nodes in Neo4j.
  - Implements dynamic lifecycle transitions:
    - **Added**: Instantiates and launches new SCP instances bound to configured host, port, and AE title.
    - **Changed**: Drains active association threads on old instance while launching new SCP with updated configuration.
    - **Removed**: Drains active associations until completion before fully stopping.
  - Strictly negotiates and honors configured `dicom_services` (SOP Classes) and `transfer_syntaxes` during association negotiation.
  - Provides C-ECHO verification SCU and C-STORE Part-10 blackbox recording.
* **`dicomweb_service.py`**:
  - Implements DICOMweb (PS 3.18) operations backed by Neo4j Knowledge Graph.
  - QIDO-RS: Fast query engine for Studies, Series, and Instances directly from graph node properties, computing live series/instance counts and modalities via relationship traversal.
  - WADO-RS: Single instance Part-10 file retrieval and multipart/related bulk retrieval for studies and series by resolving `storage_uri` via `media_service`.
  - STOW-RS: Ingestion endpoint supporting raw binary and `multipart/related` payloads with blackbox persistence and instance provenance tracking.
* **`dicom_dump_service.py`**:
  - Parses stored DICOM Part-10 objects (via `dicomweb_service.find_instance_storage_info` and async `media_service.read`) into a GitHub-Flavored Markdown table (`Tag`, `VR`, `Length`, `Data`, `Description`) with exact wire byte lengths, `>`/`>>` nested sequence prefixes, `Item #N` separator rows, binary VR skipping, private creator resolution, ReBAC scoping, and `AuditAction.DICOM_INSTANCE_DUMPED` auditing.
  - Exposed via `GET /api/v1/dicom/instances/{sop_instance_uid}/dump` (`text/markdown; charset=utf-8`) and MCP tool `dump_dicom_instance`.
* **`mcp_service.py`**:
  - Exposes administrative and diagnostic MCP tools: `health_check`, `generate_mock_dicom`, `ingest_dicom_file`, `dump_dicom_instance`, `list_patients`, `get_patient_graph`, `soft_delete_relationship`, `restore_relationship`, `search_reports`, `locate_imaging_order`, `get_encounter_clinical_context`, `execute_cypher`, `echo_scu`, `get_system_info`, `update_system_info`, `bootstrap_system_defaults`, `list_dicom_configurations`, `get_dicom_configuration`, `create_dicom_configuration`, `update_dicom_configuration`, `delete_dicom_configuration`, `restore_dicom_configuration`, `list_llm_configurations`, `get_llm_configuration`, `upsert_llm_configuration`, `assign_llm_configuration_to_group`, `dissociate_llm_configuration_from_group`, `delete_llm_configuration`, `restore_llm_configuration`.


### 3.5 Actor Subsystem (`actor/`)
* **`dicom_ingestion_actor.py`**:
  - `DicomIngestionActor`: Subclasses `pykka.ThreadingActor` to process ingestion tasks asynchronously in a background worker thread.
  - Handles messages: `PING`, `INGEST_FILE`, `INGEST_MOCK`.
  - Maintains processed counters and execution status.
* **`fhir_actor.py`**:
  - `FhirActor`: Subclasses `pykka.ThreadingActor` with a dedicated event loop to fetch FHIR R4B encounter bundles, register graph nodes/relationships, link `:Encounter` nodes to their target `:Group`, and dispatch fire-and-forget text indexing tasks for persisted `DiagnosticReport` resources via `notify_text_index()`.
* **`text_index_actor.py`**:
  - `TextIndexActor`: Subclasses `pykka.ThreadingActor` to extract and persist model-agnostic `:SearchDocument` nodes and `:HAS_TEXT` relationships in Neo4j asynchronously (no LLM or embedding computation at ingestion time).
  - Handles `PING`, `STATUS`, and `TextIndexMessage` (`type="INDEX_RESOURCE"`) dispatched by `TextIndexMethod` (`DIAGNOSTIC_REPORT`, invoking `DiagnosticReportService.parse_diagnostic_report()` and `register_report_texts()`).
  - Accepts the full FHIR R4B `DiagnosticReport` resource, optional `group_context` / `group_id`, and optional `test_id`, and exposes singleton helpers `get_text_index_actor()`, `stop_text_index_actor()`, and `notify_text_index()`.
  - Stopped cleanly during FastAPI lifespan shutdown after `FhirActor` and before `AuditActor` / Neo4j driver close.

### 3.6 API Subsystem (`api/`) & CLI (`cli.py`)
* **`main.py`**:
  - FastAPI application factory with lifespan managing driver startup and shutdown.
  - Mounts MCP SSE server at `/mcp`.
  - HTTP middleware binding request ID and timing to structlog context.
* **`api/v1/endpoints/llm.py`**:
  - REST endpoints under `/api/v1/configurations/llm` (`GET`, `POST`, `GET /{config_id}`, `PUT /{config_id}`, `POST /{config_id}/assign`, `DELETE /{config_id}/groups/{group_id}`, `DELETE /{config_id}`, `POST /{config_id}/restore`) enforcing `PLATFORM_ADMIN`/`Admin` roles on mutations and masking `api_key`.
* **`cli.py` & `cli/configure.py`**:
  - Typer CLI (`gosmart-graphite`) providing terminal management: `start`, `health`, `mock`, `ingest`, `patients`, `query`, `echo`, `mcp`, `admin`, and `configure llm-config`.

---

## 4. Neo4j Knowledge Graph Data Model

```mermaid
erDiagram
    PATIENT {
        string patient_id PK
        string patient_name
        string patient_birth_date
        string patient_sex
        datetime created_at
        datetime updated_at
    }
    STUDY {
        string study_instance_uid PK
        string study_date
        string study_time
        string study_description
        string accession_number
        datetime created_at
    }
    SERIES {
        string series_instance_uid PK
        int series_number
        string modality
        string series_description
        string body_part_examined
        datetime created_at
    }
    INSTANCE {
        string sop_instance_uid PK
        string sop_class_uid
        int instance_number
        string transfer_syntax_uid
        string storage_uri
        int file_size_bytes
        string Source
        string SourceIdentity
        string Destination
        string DestinationIdentity
        datetime created_at
    }
    SYSTEM {
        string id PK
        string name
        string owner
        string address
        string email
        string phone
        string serial_number
        datetime installed_at
        datetime created_at
    }
    DICOM_CONFIGURATION {
        string id PK
        string ae_title
        string roles
        string host
        int port
        boolean is_promiscuous
        boolean tls_enabled
        datetime created_at
    }
    GROUP {
        string id PK
        string name
        string code
        string group_type
    }
    LLM_CONFIG {
        string id PK
        string tag
        string provider
        string model
        int dimensions
        int dimensions_truncated
    }

    SYSTEM ||--o{ DICOM_CONFIGURATION : HAS_DICOM_CONFIGURATION
    GROUP ||--o{ LLM_CONFIG : HAS_LLM_CONFIG
    PATIENT ||--o{ STUDY : HAS_STUDY
    STUDY ||--o{ SERIES : HAS_SERIES
    SERIES ||--o{ INSTANCE : HAS_INSTANCE
```
