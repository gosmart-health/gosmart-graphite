# DICOM Conformance Statement

| Field | Value |
|:------|:------|
| **Document Title** | DICOM Conformance Statement for Gosmart.Health GRAPHITE (DICOM Graph Server & VNA) |
| **Software Name** | `gosmart-graphite` |
| **Software Release** | Version 0.1.4 |
| **Document Release Date** | 2026-12-25 |
| **Standard Compliance** | NEMA PS 3.1 – PS 3.22 (DICOM Standard 2024c / 2025) |
| **Document Identifier** | `DCS-GSGS-001` |

!!! important "Product Classification & Intended Use"
    **Gosmart.Health GRAPHITE** (`gosmart-graphite`) is a graph-native **Vendor Neutral Archive (VNA)** and medical imaging knowledge engine. It provides standard DICOM Upper Layer network communication (DIMSE), DICOMweb (`QIDO-RS`, `WADO-RS`, `WADO-URI`, `STOW-RS`), graph-topological persistence (Neo4j), Pykka actor-based asynchronous processing, and headless control via CLI and [Model Context Protocol (MCP)](../mcp/index.md) tool interfaces.

    It is intended to function as an enterprise medical image archive and research platform supporting **C-STORE**, **C-FIND**, **C-GET**, **C-MOVE**, and **C-ECHO** network transactions as well as **PS 3.18 DICOMweb** RESTful services with zero dependency on client web UIs.

## 1. Conformance Statement Overview

Gosmart.Health GRAPHITE provides standard DICOM Part 10 file storage, hierarchical metadata indexing into a Neo4j property graph, DICOM Upper Layer (DIMSE) network communication over TCP/IP as both a Service Class Provider (SCP) and Service Class User (SCU), and DICOMweb (PS 3.18) Origin-Server RESTful services (`QIDO-RS`, `WADO-RS`, `WADO-URI`, and `STOW-RS`).

### 1.1 Network Services Supported

The following table summarizes the network services, roles, and SOP Classes supported by `gosmart-graphite`:

| SOP Class Name | SOP Class UID | Service Class User (SCU) | Service Class Provider (SCP) |
|:---|:---|:---:|:---:|
| **Verification** | | | |
| Verification SOP Class | `1.2.840.10008.1.1` | **Yes** | **Yes** |
| **Query/Retrieve - FIND** | | | |
| Patient Root Query/Retrieve Information Model - FIND | `1.2.840.10008.5.1.4.1.2.1.1` | **Yes** | **Yes** |
| Study Root Query/Retrieve Information Model - FIND | `1.2.840.10008.5.1.4.1.2.2.1` | **Yes** | **Yes** |
| Modality Worklist Information Model - FIND | `1.2.840.10008.5.1.4.31` | **Yes** | **Yes** |
| **Query/Retrieve - GET** | | | |
| Patient Root Query/Retrieve Information Model - GET | `1.2.840.10008.5.1.4.1.2.1.3` | **Yes** | **Yes** |
| Study Root Query/Retrieve Information Model - GET | `1.2.840.10008.5.1.4.1.2.2.3` | **Yes** | **Yes** |
| **Query/Retrieve - MOVE** | | | |
| Patient Root Query/Retrieve Information Model - MOVE | `1.2.840.10008.5.1.4.1.2.1.2` | **Yes** | **Yes** |
| Study Root Query/Retrieve Information Model - MOVE | `1.2.840.10008.5.1.4.1.2.2.2` | **Yes** | **Yes** |
| **Storage (C-STORE & Retrieve Sub-Operations)** | | | |
| Computed Tomography (CT) Image Storage | `1.2.840.10008.5.1.4.1.1.2` | **Yes** | **Yes** |
| Enhanced CT Image Storage | `1.2.840.10008.5.1.4.1.1.2.1` | **Yes** | **Yes** |
| Magnetic Resonance (MR) Image Storage | `1.2.840.10008.5.1.4.1.1.4` | **Yes** | **Yes** |
| Enhanced MR Image Storage | `1.2.840.10008.5.1.4.1.1.4.1` | **Yes** | **Yes** |
| Secondary Capture Image Storage | `1.2.840.10008.5.1.4.1.1.7` | **Yes** | **Yes** |
| Multi-frame Grayscale Byte Secondary Capture Image Storage | `1.2.840.10008.5.1.4.1.1.7.2` | **Yes** | **Yes** |
| Multi-frame Grayscale Word Secondary Capture Image Storage | `1.2.840.10008.5.1.4.1.1.7.3` | **Yes** | **Yes** |
| Multi-frame True Color Secondary Capture Image Storage | `1.2.840.10008.5.1.4.1.1.7.4` | **Yes** | **Yes** |
| Digital X-Ray Image Storage - For Presentation | `1.2.840.10008.5.1.4.1.1.1.1` | **Yes** | **Yes** |
| Digital X-Ray Image Storage - For Processing | `1.2.840.10008.5.1.4.1.1.1.1.1` | **Yes** | **Yes** |
| Digital Mammography X-Ray Image Storage - For Presentation | `1.2.840.10008.5.1.4.1.1.1.2` | **Yes** | **Yes** |
| Digital Mammography X-Ray Image Storage - For Processing | `1.2.840.10008.5.1.4.1.1.1.2.1` | **Yes** | **Yes** |
| Ultrasound Image Storage | `1.2.840.10008.5.1.4.1.1.6.1` | **Yes** | **Yes** |
| Ultrasound Multi-frame Image Storage | `1.2.840.10008.5.1.4.1.1.3.1` | **Yes** | **Yes** |
| Nuclear Medicine Image Storage | `1.2.840.10008.5.1.4.1.1.20` | **Yes** | **Yes** |
| Positron Emission Tomography (PET) Image Storage | `1.2.840.10008.5.1.4.1.1.128` | **Yes** | **Yes** |
| X-Ray Angiographic Image Storage | `1.2.840.10008.5.1.4.1.1.12.1` | **Yes** | **Yes** |
| X-Ray Radiofluoroscopic Image Storage | `1.2.840.10008.5.1.4.1.1.12.2` | **Yes** | **Yes** |
| Radiation Therapy (RT) Structure Set Storage | `1.2.840.10008.5.1.4.1.1.481.3` | **Yes** | **Yes** |
| Radiation Therapy (RT) Dose Storage | `1.2.840.10008.5.1.4.1.1.481.2` | **Yes** | **Yes** |
| Radiation Therapy (RT) Plan Storage | `1.2.840.10008.5.1.4.1.1.481.5` | **Yes** | **Yes** |
| Grayscale Softcopy Presentation State Storage (GSPS) | `1.2.840.10008.5.1.4.1.1.11.1` | **Yes** | **Yes** |
| Comprehensive SR Storage | `1.2.840.10008.5.1.4.1.1.88.33` | **Yes** | **Yes** |
| All Standard Composite Storage SOP Classes | Any valid composite UID | **Yes** | **Yes** |

### 1.2 Supported Transfer Syntaxes

The server supports negotiation and transmission across all standard uncompressed and compressed transfer syntaxes:

| Transfer Syntax Name | Transfer Syntax UID | Supported Roles |
|:---|:---|:---:|
| **Explicit VR Little Endian** (Default Transfer Syntax) | `1.2.840.10008.1.2.1` | SCP / SCU |
| **Implicit VR Little Endian** (Default Fallback) | `1.2.840.10008.1.2` | SCP / SCU |
| **Deflated Explicit VR Little Endian** | `1.2.840.10008.1.2.1.99` | SCP / SCU |
| **JPEG Baseline (Process 1)** | `1.2.840.10008.1.2.4.50` | SCP / SCU (Preferred for Color Ultrasound) |
| **JPEG 2000 Image Compression (Lossless Only)** | `1.2.840.10008.1.2.4.90` | SCP / SCU (Preferred for Monochrome Images) |
| **JPEG 2000 Image Compression** (Lossy) | `1.2.840.10008.1.2.4.91` | SCP (Accepted if proposed; never selected as preferred transcode target) |
| **RLE Lossless** | `1.2.840.10008.1.2.5` | SCP / SCU |

!!! note "On-Demand Transcoding & Graph Representation Caching"
    - **Monochrome Images** (`MONOCHROME1`, `MONOCHROME2`): Outbound `C-MOVE`, `C-GET`, and `DicomStoreScuActor` transfers prefer **JPEG 2000 Lossless Only (`1.2.840.10008.1.2.4.90`)**, falling back to the native stored transfer syntax and uncompressed Little Endian (never transcoding to lossy `.91`).
    - **Color Ultrasound** (`Modality = US` with `RGB`, `YBR_FULL*`, or `PALETTE COLOR`): Transfers prefer **JPEG Baseline Process 1 (`1.2.840.10008.1.2.4.50`)**, falling back to native syntax and uncompressed Little Endian.
    - **Graph Caching (`:HAS_REPRESENTATION`)**: Transcoded DICOM Part-10 objects and WADO-RS `/rendered` JPEG images are persisted in storage under `{storage_root}/cache/` and indexed via deterministic `(:Series)-[:HAS_REPRESENTATION]->(:Instance)` edges carrying `transfer_syntax_uid`, `transfer_syntax_name`, and WADO transformation parameters so repeat requests are served without re-conversion.

## 2. Networking & Application Data Flow

### 2.1 Application Data Flow Diagram

```mermaid
graph LR
    RemoteSCU["Remote DICOM SCU<br/>Modality / PACS / Workstation"] -->|C-ECHO RQ| VNA["Gosmart.Health GRAPHITE<br/>AE: GOSMART_GRAPHITE"]
    RemoteSCU -->|C-STORE RQ| VNA
    RemoteSCU -->|C-FIND RQ| VNA
    RemoteSCU -->|C-GET RQ| VNA
    RemoteSCU -->|C-MOVE RQ| VNA
    WebClient["DICOMweb Client<br/>Viewer / EHR / API"] -->|HTTP/HTTPS<br/>QIDO-RS / WADO-RS / WADO-URI / STOW-RS| VNA
    VNA -->|C-STORE Sub-Ops| DestinationAE["Destination DICOM AE<br/>Viewing Station / Archive"]
    VNA -->|Persist Raw Part-10 .dcm| Storage["Disk / Object Storage<br/>STORAGE_ROOT_URI"]
    VNA -->|Index Nodes & Relations| GraphDB[("Neo4j Knowledge Graph<br/>Patient -> Study -> Series -> Instance")]
    VNA -->|Structured JSON Logs| LogEngine["structlog 7-Day Auto-Rotation"]
```

### 2.2 Functional Definition of Application Entities (AEs)

#### 2.2.1 Application Entities and Dynamic Multi-SCP Architecture

The server supports both the default promiscuous Application Entity (`GOSMART_GRAPHITE`, or `ae_title="*"`) and dynamic, dedicated Application Entities configured via `(:DICOMConfiguration)` nodes in Neo4j (see [DICOM Configurations](dicom-configurations.md)):

1. **Dynamic AE Title & Role Management**: Each configuration with role `SCP` instantiates an independent SCP instance listening on its assigned port, validating Called AE Title (unless in promiscuous mode `*`).
2. **Dynamic Lifecycle**: Added configurations instantiate new SCP listeners; updated configurations preserve active association threads while launching updated SCP instances; removed configurations drain in-flight associations before stopping.
3. **Presentation Context Enforcement**: Presentation contexts accepted during association negotiation are strictly filtered by the configuration's `dicom_services` (SOP Classes) and `transfer_syntaxes`.
4. **Verification (C-ECHO)**: Accepting and responding to verification requests from remote modalities, archives, and monitoring agents.
5. **Storage (C-STORE SCP)**: Receiving incoming composite SOP Instances, persisting raw Part-10 files to `STORAGE_ROOT_URI`, extracting DICOM hierarchy tags, and notifying the `DicomIngestionActor` to index graph topology into Neo4j.
6. **Query (C-FIND SCP)**: Receiving query requests for Patient Root, Study Root, and Modality Worklist information models, executing Cypher queries in Neo4j, and returning matching dataset identifiers.
7. **Retrieve (C-GET SCP)**: Receiving retrieve requests and transmitting matching SOP instances back across the same association using C-STORE sub-operations.
8. **Move (C-MOVE SCP)**: Receiving retrieve requests for designated destination Application Entities, opening secondary C-STORE SCU associations, and streaming instances to the requested target.

### 2.3 Sequencing of Real-World Activities

1. **Storage Workflow**:
    - Remote SCU establishes association with the local SCP AE (default `GOSMART_GRAPHITE`).
    - SCU sends `C-STORE-RQ` with dataset.
    - The SCP verifies the presentation context and receives the byte stream.
    - Raw dataset is saved to `STORAGE_ROOT_URI/{sop_instance_uid}.dcm`.
    - `DicomIngestionActor` receives parsed metadata and merges `(:Patient)`, `(:Study)`, `(:Series)`, and `(:Instance)` nodes in Neo4j with unique constraints.
    - `C-STORE-RSP` (Status `0x0000` Success) is returned to the SCU.
2. **Query Workflow**:
    - Remote SCU sends `C-FIND-RQ` (for example, Study Root level for `PatientID` or `StudyDate`).
    - The SCP maps query keys to Cypher query parameters and executes an indexed lookup in Neo4j.
    - For each matching study, series, or instance, a `C-FIND-RSP` with status `0xFF00` (Pending) is returned.
    - A final `C-FIND-RSP` with status `0x0000` (Success) completes the transaction.
3. **Retrieve (Move / Get) Workflow**:
    - Remote SCU sends `C-MOVE-RQ` or `C-GET-RQ` specifying `StudyInstanceUID` or `SOPInstanceUID`.
    - The SCP queries Neo4j for storage URIs of matching instances.
    - For C-MOVE: the server opens a secondary association with the destination AE Title and issues `C-STORE-RQ` sub-operations.
    - For C-GET: the server streams instances directly over the established association.
    - Progress responses (`0xFF00`) indicate remaining and completed sub-operations, followed by status `0x0000`.

## 3. AE Specifications

### 3.1 Local AE Specification (`GOSMART_GRAPHITE`)

#### 3.1.1 Association Policies

- **General**: The default maximum PDU size is `16,382` bytes (configurable via `GOSMART_GS_DICOM_MAX_PDU` up to `65,536` bytes).
- **Number of Associations**: Supports up to 20 concurrent inbound associations.
- **Asynchronous Nature**: Does not support asynchronous window negotiation (single outstanding transaction per association).

#### 3.1.2 Association Initiation Policy

The local AE initiates associations under the following real-world conditions:

- Executing C-ECHO verification SCU (via CLI `gosmart-graphite echo` / `gosmart-gs echo` or MCP tool `echo_scu`).
- Executing outbound C-STORE SCU transfers (via CLI `gosmart-graphite send` or `StoreSCUActor`).
- Executing C-MOVE retrieve sub-operations to transmit requested DICOM objects to designated remote AE Titles.

#### 3.1.3 Association Acceptance Policy

By default, the local AE accepts associations from any calling AE Title (promiscuous acceptance mode for local network testing and integration), or rejects unknown calling AE Titles when strict AE configuration enforcement is enabled via `(:DICOMConfiguration)` nodes.

### 3.2 SOP Specific Conformance for Query/Retrieve Services

#### 3.2.1 C-FIND SCP Attributes Supported

The following attributes are indexed in the Neo4j Knowledge Graph and supported for matching and return in C-FIND operations:

| Tag | Attribute Name | Matching Supported | Return Supported |
|:---|:---|:---:|:---:|
| `(0010,0010)` | Patient's Name | Single Value, Wildcard (`*`, `?`) | Yes |
| `(0010,0020)` | Patient ID | Single Value, List of UIDs | Yes |
| `(0010,0030)` | Patient's Birth Date | Single Value, Range (`-`) | Yes |
| `(0010,0040)` | Patient's Sex | Single Value | Yes |
| `(0020,000D)` | Study Instance UID | Single Value, List of UIDs | Yes |
| `(0008,0020)` | Study Date | Single Value, Range (`-`) | Yes |
| `(0008,0030)` | Study Time | Single Value, Range (`-`) | Yes |
| `(0008,0050)` | Accession Number | Single Value, Wildcard | Yes |
| `(0008,1030)` | Study Description | Single Value, Wildcard | Yes |
| `(0008,0060)` | Modality | Single Value | Yes |
| `(0020,000E)` | Series Instance UID | Single Value, List of UIDs | Yes |
| `(0020,0011)` | Series Number | Single Value | Yes |
| `(0008,103E)` | Series Description | Single Value, Wildcard | Yes |
| `(0008,0018)` | SOP Instance UID | Single Value, List of UIDs | Yes |
| `(0020,0013)` | Instance Number | Single Value | Yes |

## 4. DICOMweb Services Conformance (NEMA PS 3.18)

Gosmart.Health GRAPHITE acts as a **DICOMweb Origin-Server** under the base HTTP/HTTPS path `/dicomweb`. All DICOMweb endpoints are powered by the Neo4j Knowledge Graph and `STORAGE_ROOT_URI` (local or cloud object storage).

### 4.1 DICOMweb Service Summary

| Service | PS 3.18 Reference | Role | Primary Media Types |
|:---|:---|:---:|:---|
| **QIDO-RS** (Search) | PS 3.18 §10.6 | Origin-Server | `application/dicom+json` |
| **WADO-RS** (Retrieve — Part-10 & Rendered) | PS 3.18 §10.4 | Origin-Server | `application/dicom`, `multipart/related; type="application/dicom"`, `image/jpeg`, `multipart/related; type="image/jpeg"` |
| **WADO-URI** (Legacy Retrieve) | PS 3.18 §9 | Origin-Server | `application/dicom`, `image/jpeg` |
| **STOW-RS** (Store) | PS 3.18 §10.5 | Origin-Server | Request: `application/dicom`, `multipart/related; type="application/dicom"`; Response: `application/dicom+json` |

### 4.2 QIDO-RS (Search Transaction)

QIDO-RS queries execute against indexed Neo4j graph properties and return `application/dicom+json` arrays (HTTP `200`).

#### 4.2.1 Supported Endpoints

| Resource Level | HTTP Method & Path |
|:---|:---|
| Studies | `GET /dicomweb/studies` |
| Series (all or scoped to Study) | `GET /dicomweb/series`, `GET /dicomweb/studies/{study_uid}/series` |
| Instances (all or scoped to Series) | `GET /dicomweb/instances`, `GET /dicomweb/studies/{study_uid}/series/{series_uid}/instances` |

#### 4.2.2 Supported Query Parameters

| Query Parameter | Level(s) | Description |
|:---|:---|:---|
| `PatientID` | Studies | Filter by Patient ID `(0010,0020)` |
| `PatientName` | Studies | Filter by Patient's Name `(0010,0010)` |
| `StudyInstanceUID` | Studies | Filter by Study Instance UID `(0020,000D)` |
| `StudyDate` | Studies | Filter by Study Date `(0008,0020)` |
| `AccessionNumber` | Studies | Filter by Accession Number `(0008,0050)` |
| `SeriesInstanceUID` | Series | Filter by Series Instance UID `(0020,000E)` |
| `Modality` | Series | Filter by Modality `(0008,0060)` |
| `SOPInstanceUID` | Instances | Filter by SOP Instance UID `(0008,0018)` |
| `limit` | Studies, Series, Instances | Maximum results returned (`1`–`1000`, default `100`) |

#### 4.2.3 Returned DICOM JSON Attributes

| Level | Tag | VR | Attribute Name |
|:---|:---|:---:|:---|
| **Study** | `(0010,0010)` | `PN` | Patient's Name |
| **Study** | `(0010,0020)` | `LO` | Patient ID |
| **Study** | `(0010,0030)` | `DA` | Patient's Birth Date |
| **Study** | `(0010,0040)` | `CS` | Patient's Sex |
| **Study** | `(0020,000D)` | `UI` | Study Instance UID |
| **Study** | `(0008,0020)` | `DA` | Study Date |
| **Study** | `(0008,0030)` | `TM` | Study Time |
| **Study** | `(0008,1030)` | `LO` | Study Description |
| **Study** | `(0008,0050)` | `SH` | Accession Number |
| **Study** | `(0008,0061)` | `CS` | Modalities in Study |
| **Study** | `(0020,1206)` | `IS` | Number of Study Related Series |
| **Study** | `(0020,1208)` | `IS` | Number of Study Related Instances |
| **Series** | `(0020,000D)` | `UI` | Study Instance UID |
| **Series** | `(0020,000E)` | `UI` | Series Instance UID |
| **Series** | `(0008,0060)` | `CS` | Modality |
| **Series** | `(0008,103E)` | `LO` | Series Description |
| **Series** | `(0018,0015)` | `CS` | Body Part Examined |
| **Series** | `(0020,0011)` | `IS` | Series Number |
| **Series** | `(0020,1209)` | `IS` | Number of Series Related Instances |
| **Instance** | `(0020,000D)` | `UI` | Study Instance UID |
| **Instance** | `(0020,000E)` | `UI` | Series Instance UID |
| **Instance** | `(0008,0018)` | `UI` | SOP Instance UID |
| **Instance** | `(0008,0016)` | `UI` | SOP Class UID |
| **Instance** | `(0020,0013)` | `IS` | Instance Number |

### 4.3 WADO-RS (Retrieve Transaction)

#### 4.3.1 DICOM Part-10 Retrieval

| HTTP Method & Path | Response Media Type | Notes |
|:---|:---|:---|
| `GET /dicomweb/studies/{study_uid}` | `multipart/related; type="application/dicom"` | All SOP Instances in the Study |
| `GET /dicomweb/studies/{study_uid}/series/{series_uid}` | `multipart/related; type="application/dicom"` | All SOP Instances in the Series |
| `GET /dicomweb/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}` | `application/dicom` (or `image/jpeg`) | Supports `Accept: ...; transfer-syntax=<uid\|*>` negotiation with on-demand transcoding and `:HAS_REPRESENTATION` graph caching. When `Accept` includes `image/jpeg` without `application/dicom`, returns a cached rendered JPEG. |

#### 4.3.2 Rendered Retrieval (`/rendered`)

| HTTP Method & Path | Response Media Type | Notes |
|:---|:---|:---|
| `GET /dicomweb/studies/{study_uid}/rendered` | `multipart/related; type="image/jpeg"` | Rendered JPEG for every renderable instance in the Study |
| `GET /dicomweb/studies/{study_uid}/series/{series_uid}/rendered` | `multipart/related; type="image/jpeg"` | Rendered JPEG for every renderable instance in the Series |
| `GET /dicomweb/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}/rendered` | `image/jpeg` | Rendered JPEG for a single instance (default `frame=1`) |
| `GET /dicomweb/studies/{study_uid}/series/{series_uid}/instances/{sop_uid}/frames/{frame_list}/rendered` | `image/jpeg` or `multipart/related; type="image/jpeg"` | 1-based comma-separated `frame_list`. Single frame without `Accept: multipart/related` returns `image/jpeg`; otherwise returns `multipart/related; type="image/jpeg"`. |

**Supported Rendered Query Parameters:**

| Parameter | Format / Range | Description |
|:---|:---|:---|
| `quality` | integer `1`–`100` | JPEG encoding quality |
| `rows` | integer `>= 1` | Target output height in pixels |
| `columns` | integer `>= 1` | Target output width in pixels |
| `viewport` | `vw,vh` | PS 3.18 viewport dimensions (width, height) |
| `window` | `center,width[,shape]` | VOI LUT window center, width, and optional shape (e.g., `LINEAR`, `SIGMOID`) |
| `frame` | integer `>= 1` | 1-based frame index for `/instances/{sop_uid}/rendered` (default `1`) |

!!! note "Unsupported WADO-RS Sub-Resources"
    `/metadata`, `/bulkdata`, `/thumbnail`, and raw uncompressed `/frames/{frame_list}` (non-rendered pixel data) sub-resources are not currently exposed.

### 4.4 WADO-URI (Legacy Retrieve — PS 3.18 §9)

| HTTP Method & Path | Required Parameters | Optional Parameters | Response Media Type |
|:---|:---|:---|:---|
| `GET /dicomweb/wado` | `requestType=WADO`, `studyUID`, `seriesUID`, `objectUID` | `contentType` (`application/dicom` default or `image/jpeg`), `frameNumber` (`>= 1`, default `1`), `imageQuality` (`1`–`100`), `rows`, `columns`, `windowCenter`, `windowWidth` | `application/dicom` or `image/jpeg` |

### 4.5 STOW-RS (Store Transaction — PS 3.18 §10.5)

- **Endpoint**: `POST /dicomweb/studies`
- **Accepted Request `Content-Type`**: `application/dicom` (single Part-10 binary) and `multipart/related; type="application/dicom"`.
- **Behavior**: Persists raw Part-10 payloads unconditionally to `STORAGE_ROOT_URI` and dispatches asynchronous `DicomIngestionActor` indexing scoped to the caller's active group context (falling back to primary group affiliation or the catch-all group).
- **Response**: `application/dicom+json` containing `00081199` (Referenced SOP Sequence) for stored instances and/or `00081198` (Failed SOP Sequence with Failure Reason `00081197`) for failed instances. Returns HTTP `200` if at least one instance is stored, or HTTP `400` otherwise.

### 4.6 Security, ReBAC & Audit Logging

- All `/dicomweb/*` endpoints require authenticated callers (`get_current_user`) and enforce group-scoped Relationship-Based Access Control (ReBAC) via `get_current_group_context` / `resolve_accessible_group_ids`.
- All QIDO-RS, WADO-RS, WADO-URI, and STOW-RS transactions emit structured `AuditLog` entries (`AuditAction.DICOMWEB_*`).

## 5. Communication Profiles

- **TCP/IP Stack**: Native Python standard library socket stack with `pynetdicom` 3.0.4+ Upper Layer protocol framing over IPv4 and IPv6.
- **Physical Media**: IEEE 802.3 (Ethernet) 10/100/1000/10000 Mbps.
- **Security & TLS Profiles**: Supports TLS 1.3 encryption for DICOM Upper Layer associations in healthcare enterprise configurations (configurable per `DICOMConfiguration` node via `tls_enabled`, `tls_cert_path`, `tls_key_path`, `tls_ca_path`, and `tls_ciphers`).

## 6. Configuration

Process-level defaults are configured through environment variables (`GOSMART_GS_*`) or `.env` — see [Environment Variables](environment-variables.md#dicom-network) for the full reference, and [DICOM Configurations](dicom-configurations.md) for runtime graph-resident AE settings (note that the local development starter template `devop-scripts/dicom_config.template.json` uses `GOSMART_GS` as an example AE Title):

| Parameter | Default Value | Configurable | Description |
|:---|:---|:---:|:---|
| `GOSMART_GS_DICOM_AE_TITLE` | `GOSMART_GRAPHITE` | Yes | Default local DICOM Application Entity Title |
| `GOSMART_GS_DICOM_SCP_PORT` | `11112` | Yes | DICOM Upper Layer TCP Listener Port |
| `GOSMART_GS_DICOM_MAX_PDU` | `16382` | Yes | Maximum PDU Receive Packet Size (bytes) |
| `GOSMART_GS_STORAGE_ROOT_URI` | `file:///tmp/gosmart_dicom_storage` | Yes | Binary Part-10 file storage location |
| `GOSMART_GS_DB_CONNECTION_URI` | `bolt://localhost:7687` | Yes | Neo4j Knowledge Graph Bolt URI |
| `GOSMART_GS_LOG_ROTATION_DAYS` | `7` | Yes | Audit and system log auto-rotation schedule |
