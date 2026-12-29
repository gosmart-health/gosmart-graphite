# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> ### PRE-RELEASE PRODUCT - RAPID CHANGES + BREAKING CHANGES
> 
> Please be aware that this product is still in active development with
> rapid development iterations and frequent breaking changes.

## [0.1.6] - 2026-12-29

### Added

- **HL7 v2 Plain MLLP Interface & `ORU^R01` FHIR Trigger (#41)**:
  - Added per-group `HL7Configuration` Neo4j node (`AuditableNode`), `HasHl7ConfigRelation` (`HAS_HL7_CONFIG`), schema constraint/indexes (`db/config_schema.cypher`), and `HL7ConfigService` with active port conflict checks.
  - Added zero-dependency HL7 v2 parser and dynamic `ACK^<trigger>` builder (`service/hl7_parser.py`) extracting strictly Accession Number fields (`OBR-20.1` → `OBR-18.1` → `OBR-3.1` → `OBR-2.1` → `ORC-3.1` → `ORC-2.1` → `ORC-25`).
  - Added extensible `Hl7MessageRouter`, `Hl7MllpInstance`, and `Hl7MllpManager` (`service/hl7_mllp_service.py`) with `ORU^R01` pre-registered as a fire-and-forget trigger dispatching to `FhirActor`.
  - Added `FhirFetchScope` (`all`, `oru_report`) and `trigger_source` to `FhirIngestionMessage`, plus `FhirService.fetch_oru_resources_by_accession()` fetching only `Encounter`, `Condition`, and `DiagnosticReport` (`preliminary`, `final`, `corrected`) and logging `Encounter.status == "finished"`.
  - Added `/api/v1/hl7` REST endpoints (`/status`, `/start`, `/stop`, `/simulate`, `/configs`), `GOSMART_GS_HL7_*` base defaults (`HL7_ENABLED=false`), audit actions (`HL7_*`), and unit tests.

### Fixed

- **`FhirActor` Accession-Only Dispatch**: Relaxed `FhirActor.on_receive()` to process messages when either `study_uid` or `accession_number` is present (previously skipped when `study_uid` was empty), added bounded exponential backoff retries on transient HTTP/network errors (`429`/`5xx`/timeout/connect), and invalidated the Encounter context cache after upsert.

## [0.1.5] - 2026-12-28

### Added

- **MCP `search_reports` Tool (#38)**: Exposed hybrid Lucene + LLM-expanded cosine reranking search via MCP (`service/mcp_service.py`), added multi-group ReBAC scoping (`accessible_group_ids`, fail-closed on `[]`, intersection with explicit `group_id`) to `SearchService`, restricted `include_deleted=True` to admin roles, added `AuditAction.REPORTS_SEARCHED`, and updated `execute_cypher` docstring and MCP docs.
- **`SearchDocument` Backfill Script**: Added idempotent `scripts/backfill_search_documents.py` (with `--dry-run`, `--test-id`, and `--limit`) to index existing `:DiagnosticReport` nodes into `:SearchDocument` + `[:HAS_TEXT]`.

### Changed

- **Dependency Upgrades & Pinning**: Upgraded and pinned runtime dependencies in `pyproject.toml` / `uv.lock` (`cryptography 51.0.1`, `fastapi 0.170.1`, `fhir-resources 8.4.0`, `gcsfs 2026.12.0`, `genkit` / `genkit-google-genai` / `genkit-ollama 0.15.0`, `httpx 0.29.0`, `mcp 2.4.1`, `numpy 2.5.5`, `pydantic-settings 2.16.4`, `pykka 4.6.0`, `pyrefly 1.5.3`, `python-multipart 0.0.37`, `typer 0.30.3`, `uvicorn 0.58.0`).

### Changed (Breaking)

- **Lucene Full-Text Indexing & Hybrid Retrieve-and-Rerank Search (#35)**: Replaced persisted `:Embedding` / `[:EMBEDS]` / HNSW `embedding_vector_idx` ingestion with model-agnostic `:SearchDocument` nodes linked via `[:HAS_TEXT]` and indexed by Neo4j Lucene `FULLTEXT` index `report_text_fulltext_idx` (`db/search_schema.cypher`).
  - Renamed indexing-only components away from embedding terminology: `model/search_document.py` (`SearchDocument`, `HasTextRelation`), `actor/text_index_actor.py` (`TextIndexActor`, `TextIndexMethod`, `TextIndexMessage`, `notify_text_index`, `stop_text_index_actor`), and `DiagnosticReportService.register_report_texts()` (removed `compute_embeddings()`).
  - Extracted shared Genkit provider/client creation and thread-safe caching into `service/genkit_client.py`.
  - Added `QueryExpansionService` (`LLM_Config.tag = 'query-expansion'`, up to 3 alternates, graceful fallback with warning log on unconfigured/error/timeout).
  - Rewrote `SearchService` with escaped Lucene `OR` retrieval (filtered over-fetch `min(candidate_k * 4, 1000)` capped at `candidate_k = min(max(limit * 5, 50), 200)`), bounded-concurrency query-time vectorization, tenant/model-safe `EmbeddingLRUCache`, `max(cosine)` reranking (`matched_query`, `lucene_score`, `document_id`), and post-LIMIT context hydration.

### Fixed

- **Group Traversal Performance (`group_service._build_my_group_query`)**: Replaced the unbounded `VarLengthExpand(All) *0..8` Cypher query (which scanned all `:Group` nodes and expanded ~1.37M estimated paths on larger graphs) with a level-by-level BFS anchored on `start.id = $node_id` that stops at the earliest hop containing an active `:Group`.

## [0.1.4] - 2026-12-25

### Added

- **FHIR Encounter Clinical Context & ServiceRequest Locator**: Exposed REST endpoints (`/fhir/service-requests/locate`, `/fhir/encounters/{encounter_id}/context`) and MCP tools (`locate_imaging_order`, `get_encounter_clinical_context`) backed by a configurable in-memory TTL cache, along with FHIR context models (`model/fhir/context.py`), short coding/codeable-concept formatting helpers (`model/fhir/macros.py`), and audit actions (`FHIR_ENCOUNTER_CONTEXT_ACCESSED`, `FHIR_SERVICE_REQUEST_LOCATED`).
- **DICOMweb (PS 3.18) Conformance Documentation**: Added Section 4 to `docs/zensical/docs/configuration/dicom-conformance-statement.md` covering QIDO-RS, WADO-RS (Part-10 and rendered), WADO-URI, STOW-RS, and security/ReBAC/audit logging.

### Changed

- **Admin-Only `execute_cypher` MCP Tool**: Restricted the `execute_cypher` MCP tool to admin roles.
- **Group-Scoped Accession System & Cache Invalidation**: Passed group-scoped `accession_system` in `FhirActor` and invalidated the encounter context cache on graph/FHIR updates.

### Fixed

- **FHIR HTML Attachment Sanitization**: Sanitized `text/html` `DiagnosticReport` attachments in `fhir_service.py` using a strict tag, attribute, and URL allowlist.
- **Per-Resource Group Access Enforcement**: Scoped group-based access checks per patient, study, `ServiceRequest`, and `ImagingStudy` in `locate_imaging_order`.
- **Encounter Context Cache Audit & Invalidation**: Emitted `FHIR_ENCOUNTER_CONTEXT_ACCESSED` audit events on encounter context cache hits (`200` and `403`) and ensured encounter cache invalidation on FHIR graph/link mutations.

## [0.1.3] - 2026-12-21

### Added

- **Bidirectional Storage Migration (`StorageMigrationService` / `StorageMigrationActor`)**: Added local-to-cloud and cloud-to-local migration support with Neo4j `StorageMigrationJob` tracking (`db/migration_schema.cypher`), `InstanceNode` `previous_storage_uri` tracking, audit events, and verification/reconciliation/rollback workflows (#20).
- **Migration Surfaces (CLI, API, MCP)**: Exposed storage migration via REST API (`/storage` endpoints), CLI (`gosmart-graphite migrate`), and MCP tools, along with `GOSMART_GS_STORAGE_MIGRATION_*` and `AWS_PROFILE` configuration settings.
- **DevOps & Maintenance Scripts**: Added `devop-scripts/migrate_to_bucket.sh`, `devop-scripts/purge_missing_instances.py` (dry-run by default with `--delete` and `--prune-empty`), and `scripts/backfill_instance_metadata.py` for backfilling missing DICOM pixel/transfer-syntax metadata on legacy `Instance` nodes.
- **CLI Reference Documentation**: Added a CLI Reference section to the Zensical docs covering `admin`, `commands`, `configure`, and `migrate`, and updated `docs/zensical/zensical.toml`, `README.md`, and environment variable docs.

### Fixed

- **Cloudflare R2 / S3-Compatible `SignatureDoesNotMatch`**: Configured `MediaService` S3 clients with custom `AWS_ENDPOINT_URL` to strip trailing slashes and apply `signature_version="s3v4"`, path-style addressing, and `request_checksum_calculation` / `response_checksum_validation = "when_required"` for compatibility with `botocore >= 1.36` (verified against GCS and Cloudflare R2).
- **Redundant Storage Reads During C-MOVE**: Cached `_classify_instance_record()` results and parsed DICOM header metadata on instance records in `PyNetDicomService` so `build_outbound_move_contexts()` and `_prepare_dataset_for_subop()` do not download the same object twice.
- **Migration Job Lookup by `job_key`**: Updated `StorageMigrationService.get_job_sync()` to match either `id` or `job_key` so `mig-...` keys work directly in CLI commands like `migrate rollback`.
- **Cloud Storage Handling in DICOM Services**: Added cloud URI support in `DicomStoreScuActor`, local staging for cloud-backed uploads in `DicomIngestionActor`, and guards in `get_storage_path()` for `dicom_service` and `dicomweb_service`.

### Changed

- **Cleaner Retrieval & Cache Lookup Logs**: Added `include_wado_fields` to `GraphService.get_cached_representation_sync()` (set to `False` in `DicomTranscodeActor._handle_transcode_dicom()`) to avoid unused `wado_*` Neo4j `01N52` warnings, and raised `openjpeg.encode` and `gcsfs` logger levels to `WARNING`.

## [0.1.2] - 2026-12-19

### Added

- **Configurable MCP Transport Security**: Added `GOSMART_GS_MCP_ENABLE_DNS_REBINDING_PROTECTION` (default `false`), `GOSMART_GS_MCP_ALLOWED_HOSTS`, and `GOSMART_GS_MCP_ALLOWED_ORIGINS` settings to `Settings` (`core/config.py`), wired into StreamableHTTP, SSE, and standalone CLI MCP transports via `get_mcp_transport_security()`.

### Fixed

- **Remote MCP Access (LAN / `.local` / Tailscale)**: Disabled the MCP Python SDK's loopback-only DNS rebinding protection by default so remote MCP clients connecting over LAN or Tailscale no longer receive HTTP 421 (`Invalid Host header`), while preserving `MCPAuthMiddleware` authentication and allowing operators to opt in to strict `Host`/`Origin` allowlisting (#16).

## [0.1.1] - 2026-11-23

### Added

- **Semantic Vector Search (`SearchService`)**: Neo4j vector similarity search
  (`SearchResult`, `SearchIncludeLabel`) using Cypher 25 `SEARCH` syntax with
  automatic cached fallback to `db.index.vector.queryNodes` and exact cosine
  fallback when HNSW candidate pools saturate. Supports group-scoped filtering,
  target label/field filters, minimum score thresholds, deletion handling,
  `test_id` isolation, and opt-in context node hydration (`Encounter`,
  `FHIR_Patient`, `ImagingStudy`, `Patient`, `Study`).
- **Decoupled Embedding Models & Background `EmbeddingActor`**: Added
  `Embedding` (with required source `text` persistence and deterministic
  target-scoped IDs) and `EmbedsRelation` (`:EMBEDS`) models, plus Pykka-based
  `EmbeddingActor` with fire-and-forget `notify_embedding` dispatch from
  `FhirActor` after `DiagnosticReport` ingestion.
- **DiagnosticReport Parsing & Embedding (`DiagnosticReportService`)**: Added
  base64 `presentedForm` MIME detection and decoding (text, HTML, XML, RTF,
  PDF), findings/conclusion extraction (preferring structured
  `DiagnosticReport.conclusion`), group and embedding `LLM_Config` resolution
  with `Encounter` and `LostAndFound` fallbacks, concurrent findings/conclusion
  embedding computation, and Neo4j `:EMBEDS` registration.
- **FHIR Configuration Service & `configure` CLI**: Added `FHIRConfiguration`
  models, `HasFhirConfigRelation` (`:HAS_FHIR_CONFIG`), `FHIRConfigService`
  Neo4j persistence and hierarchical group resolution, CLI commands for DICOM
  and FHIR configuration registration, and JSON config templates/scaffolding
  scripts (`devop-scripts/configure-cli.sh`/`.ps1`,
  `devop-scripts/scaffold_configs.sh`/`.ps1`).
- **Group Ownership & Fallback Resolution**: Added `LostAndFound` group
  initialization and fallback helpers, `my_group` upward traversal for nearest
  active group ownership, Patient/Study group association (`:BELONGS_TO` /
  `:PERFORMED_AT`), and idempotent FHIR `Encounter`-to-`Group` `:BELONGS_TO`
  linking.
- **Consolidated Cypher Schema Loader**: Added `db/schema_loader.py` and
  dedicated Cypher schema files (`system_schema.cypher`, `config_schema.cypher`,
  `dicom_schema.cypher`, `embedding_schema.cypher`) with lexical validation,
  exact file/line error reporting, and configurable startup Neo4j connectivity
  retry/backoff settings (`DEV_MODE`, `DB_CONNECT_RETRY_TIMEOUT_SEC`,
  `DB_CONNECT_RETRY_INITIAL_DELAY_SEC`, `DB_CONNECT_RETRY_MAX_DELAY_SEC`).
- **Generic `Result[T]` Envelope & Typed Actor Messages**: Added typed Pydantic
  `Result[T]` response wrapper with standardized `STATUS_*` constants
  (`model/result.py`) and structured actor message models
  (`model/actor_message.py`).
- **MkDocs Documentation Site & Developer Tooling**: Added `docs` dependency
  group (`mkdocs`, `mkdocs-material`), full MkDocs site under `docs/mkdocs/`,
  `pyrefly` static type checker dependency, interactive
  `notebooks/search_playground.ipynb`, startup ASCII logo banner, Windows
  `start.ps1` launch script, Ollama startup scripts
  (`devop-scripts/ollama-start.sh`/`.ps1`), split FHIR mock/plugin startup
  scripts, Neo4j Browser style (`devop-scripts/examples/neo4j_style.grass`), and
  Cypher Query Kit (`devop-scripts/cypher_kit.md`).

### Changed

- **Actor-Based DICOM & FHIR Ingestion Pipeline**: Migrated DICOM and FHIR
  ingestion workflows to the Pykka actor model; renamed `dicom_actor.py` to
  `dicom_ingestion_actor.py`, introduced `DICOM_STAGING_DIR` for temporary
  C-STORE staging prior to ingestion, tracked DICOM association IDs for
  release-triggered ingestion notifications, and integrated `FhirActor` with
  group linking and `EmbeddingActor` notifications.
- **Configuration-to-Group Relationship Architecture**: Overhauled `System`,
  `Group`, `DICOMConfiguration`, `FHIRConfiguration`, and `LLM_Config` graph
  relationships and ownership resolution across services, REST APIs, and CLI.
- **Modularized Model Package Layout**: Extracted shared auditable base models
  into `model/auditable.py`, DICOM configuration models into
  `model/dicom_config.py`, and renamed `model/llm.py` to `model/llm_config.py`
  while keeping public exports aligned in `model/__init__.py`.
- **Branding & Embedding Defaults**: Updated default `DICOM_AE_TITLE` from
  `GOSMART_GS` to `GOSMART_GRAPHITE`, standardized embedding tag references on
  `DEFAULT_EMBEDDING_TAG` (`embedding-v1`), and updated Ollama embedding scripts
  and vector demo notebook defaults to `embeddinggemma-2:270m`.
- **Documentation & Specifications**: Updated `README.md`, design
  specifications (`gsgs_000`, `gsgs_010`, `gsgs_030`, `gsgs_060`), and design
  notes to cover actor-based ingestion, consolidated Cypher schemas, decoupled
  embedding graphs, and Cypher 25 semantic search.

### Deprecated

- N/A.

### Removed

- Removed legacy `src/gosmart_graphite/actor/dicom_actor.py` (replaced by
  `dicom_ingestion_actor.py`) and obsolete `GroupService` helper methods.
- Removed legacy `devop-scripts/configure-llm.sh` (superseded by
  `devop-scripts/configure-cli.sh` and `devop-scripts/configure-cli.ps1`).
- Removed empty placeholder files under `docs/procedures/`.

### Fixed

- **Idempotent FHIR Graph Upserts**: Merged FHIR nodes by `uid` with
  conditional updates only when fields change, and persisted relationships
  against resolved node IDs after merges.
- **FHIR Datetime Parsing, Null Guards & R4B Consistency**: Parsed FHIR
  date/dateTime values into Python `datetime` instances before node mapping,
  added null guards for optional narrative/code/subject/encounter/HTTP client
  fields, and standardized on FHIR R4B `DiagnosticReport` models.
- **Neo4j Async Driver Event-Loop Isolation**: Isolated Neo4j async drivers per
  event loop and simplified startup schema initialization timeout checks.
- **Clean Actor Shutdown**: Added `stop_embedding_actor` to FastAPI lifespan
  teardown alongside DICOM, FHIR, and audit actors.
- **Search Error Handling**: Propagated non-syntax Neo4j errors directly in
  `SearchService` instead of falling back to legacy vector query procedures.
- **Cross-Platform Tests, Imports & Warnings**: Fixed Windows `file://` POSIX
  URI normalization and log file locking issues in unit tests, resolved concrete
  module imports (`llm_config`, `fhir_service`), and cleaned up lint/runtime
  warnings.

### Security

- Rejected path traversal filenames during Cypher schema manifest loading in
  `db/schema_loader.py` and added strict Neo4j vector index identifier
  validation/escaping in `SearchService`.

## [0.1.0] - 2026-11-16

### Added

- Initial release of **Gosmart.Health GRAPHITE** (`gosmart-graphite`): a
  high-performance DICOM Knowledge Graph backend server built on Python 3.14,
  FastAPI, Pydantic, Neo4j, pydicom, pynetdicom, and Pykka.
- FastAPI & Pydantic async REST API with automated OpenAPI schemas (`/docs`),
  strong typing, and validation.
- Neo4j knowledge graph modelling the DICOM hierarchy
  `(:Patient)-[:HAS_STUDY]->(:Study)-[:HAS_SERIES]->(:Series)-[:HAS_INSTANCE]->(:Instance)`
  with uniqueness constraints and indexed lookups.
- Auditable & immutable entity system deriving from the `Auditable` class with
  deterministic UUIDv5 IDs, `test_id` telemetry isolation, UTC Cypher
  timestamps (`CreatedAt`, `ActedAt`, `ExpiresAt`), and immutable action logs.
- Reserved `NOT_` relationship semantics for non-destructive relationship
  soft-deletion within managed Neo4j write transactions.
- DICOM header parsing, file persistence, mock dataset generation, and network
  operations (C-ECHO SCU, C-STORE SCP/SCU, Verification) via pydicom and
  pynetdicom.
- DICOMweb standard RESTful services (STOW-RS, WADO-RS, QIDO-RS).
- Pykka actor-model concurrency (`DicomIngestionActor`, `AuditActor`,
  `StoreSCUActor`) for non-blocking asynchronous ingestion, audit logging, and
  outbound Store SCU transfers.
- Dynamic DICOM SCP lifecycle with runtime configuration, presentation context
  enforcement, service class negotiation, and graceful association draining.
- Authentication & authorization: JWT access/refresh tokens, API keys
  (`gs_live_` prefix), Google OAuth2 / OIDC federated login, scoped RBAC, and
  Argon2 password hashing.
- Model Context Protocol (MCP) server with SSE, StreamableHTTP, and STDIO
  transports for AI agent integration.
- Vector embedding computation service (`EmbeddingService` / `VectorService`)
  powered by Genkit with Ollama and Google Vertex AI / Gemini providers.
- Structured audit trail with configurable retention, Neo4j persistence, and a
  background `AuditActor`.
- Docker & Docker Compose support with a multi-stage Dockerfile, health checks,
  named volumes, and an unprivileged runtime user.
- Typer-based CLI (`gosmart-graphite` / `gosmart-gs`) with `start`, `health`,
  `echo`, `send`, `mcp`, `admin`, and `configure` commands.
- CI/CD pipeline with Ruff linting, pip-audit vulnerability scanning, CycloneDX
  SBOM generation, multi-platform unit tests, and Docker build verification.
- Interactive Jupyter exploration notebook.

### Changed

- N/A (initial release).

### Deprecated

- N/A (initial release).

### Removed

- N/A (initial release).

### Fixed

- N/A (initial release).

### Security

- N/A (initial release).